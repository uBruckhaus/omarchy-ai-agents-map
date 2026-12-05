"""The local helper (2.4.0): a model server on this computer, asked directly over loopback HTTP through
plugin_ai.local_http (owner checked on the connection itself); no agent program is ever started for it.
Headless: GTK is never loaded (settings_pages runs with a gi stub), HOME and XDG folders are temporary,
and the model server is a real socket of this test on 127.0.0.1."""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import local_helper  # noqa: E402
import plugin_ai  # noqa: E402

GB = 1024 ** 3


def runtime(key="llamacpp", name="llama.cpp", models=("gemma-4-12B",), address="127.0.0.1:8080", installed=True):
    return types.SimpleNamespace(key=key, name=name, installed=installed, models=list(models), address=address)


class ModelServer:
    """A model server of our own on 127.0.0.1 (a real listening socket of this account) that keeps every
    byte it receives and answers each request with one chat completion."""

    def __init__(self, answer="the answer"):
        self.answer = answer
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.received = bytearray()
        self.requests = []          # (request line, headers, JSON body)
        self.connections = 0
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            self.closed.clear()
            data = bytearray()
            with conn:
                conn.settimeout(3)
                try:
                    while b"\r\n\r\n" not in data:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        data += chunk
                    if b"\r\n\r\n" in data:
                        head, _, body = bytes(data).partition(b"\r\n\r\n")
                        lines = head.decode("latin-1").split("\r\n")
                        headers = {k.strip().lower(): v.strip() for k, _, v in (h.partition(":") for h in lines[1:])}
                        while len(body) < int(headers.get("content-length", "0")):
                            chunk = conn.recv(65536)
                            if not chunk:
                                break
                            body += chunk
                            data += chunk
                        self.requests.append((lines[0], headers, json.loads(body or b"null")))
                        reply = json.dumps({"choices": [{"message": {"content": self.answer}}],
                                            "usage": {"prompt_tokens": 12, "completion_tokens": 3}}).encode()
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                                     + str(len(reply)).encode() + b"\r\nConnection: close\r\n\r\n" + reply)
                except OSError:
                    pass
            self.received += data
            self.closed.set()

    def close(self):
        self.sock.close()


class Temp(unittest.TestCase):
    """A temporary HOME and XDG folders (the shared run log, the app's cache), settings in memory."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state"),
            "XDG_CONFIG_HOME": str(self.home / "config"), "XDG_CACHE_HOME": str(self.home / "cache"),
            "XDG_DATA_HOME": str(self.home / "data"), "XDG_RUNTIME_DIR": str(self.home / "run")}))
        self.settings = {}
        self.enterContext(mock.patch("ai_core.setting", side_effect=lambda key: self.settings.get(key)))


class CandidatesTest(Temp):
    def test_model_servers_are_the_helpers_never_an_agent(self):
        found = local_helper.candidates([
            runtime(models=["gemma-4-12B", "qwen3-tts-0.6b", "nomic-embed-text"]),
            runtime("ollama", "Ollama", ["qwen3:8b", "gpt-oss:120b-cloud"], "127.0.0.1:11434"),
            runtime("vllm", "vLLM", ["mistral"], "127.0.0.1:8000"),           # not a port plugin_ai asks
            runtime("lmstudio", "LM Studio", ["phi-4"], "", installed=False),
        ], size_of=lambda _rt, _name: 8 * GB)
        self.assertEqual([(c.runtime, c.port, c.model) for c in found],
                         [("llamacpp", 8080, "gemma-4-12B"), ("ollama", 11434, "qwen3:8b")])
        for c in found:
            self.assertFalse(hasattr(c, "provider"))
            self.assertNotIn("Pi", local_helper.label(c))
        for gone in ("advise_argv", "advise_env", "run_profile", "pin", "resolve_candidate", "advisers"):
            self.assertFalse(hasattr(local_helper, gone), gone)

    def test_a_stopped_server_is_offered_on_its_usual_port(self):
        found = local_helper.candidates([runtime(address="")], size_of=lambda _rt, _name: 0)
        self.assertEqual(found[0].port, 8080)
        self.assertEqual(local_helper.label(found[0]), "llama.cpp at 127.0.0.1:8080 · gemma-4-12B")

    def test_the_largest_model_that_fits_is_suggested(self):
        sizes = {"small": 3 * GB, "big": 17 * GB, "huge": 40 * GB, "tiny": 1 * GB}
        found = local_helper.candidates([runtime(models=list(sizes))], size_of=lambda _rt, name: sizes[name])
        self.assertEqual(local_helper.suggest(found, 24 * GB).model, "big")
        huge = local_helper.candidates([runtime(models=["huge"])], size_of=lambda _rt, _n: 40 * GB)
        self.assertIsNone(local_helper.suggest(huge, 24 * GB))

    def test_only_a_confirmed_server_is_used_and_agent_helpers_are_void(self):
        found = local_helper.candidates([runtime(models=["big"])], size_of=lambda _rt, _n: 17 * GB)
        self.assertIsNone(local_helper.chosen(found, {}))
        self.assertEqual(local_helper.chosen(found, {"runtime": "llamacpp", "port": 8080, "model": "big"}), found[0])
        self.assertIsNone(local_helper.chosen(found, {"runtime": "llamacpp", "port": 8080, "model": "gone"}))
        old = {"agent": "pi", "provider": "llama-local", "model": "big"}     # a 2.3.x agent helper
        self.assertIsNone(local_helper.chosen(found, old))
        self.settings["ai_local_helper"] = old
        self.assertEqual(local_helper.setting(), {})
        self.settings["ai_local_helper"] = found[0].key
        self.assertEqual(local_helper.setting(), found[0].key)

    def test_normalize_address_handles_bare_hosts_and_ipv6(self):
        self.assertEqual(local_helper.normalize_address("127.0.0.1", 11434), "127.0.0.1:11434")
        self.assertEqual(local_helper.normalize_address("::1", 11434), "[::1]:11434")
        self.assertEqual(local_helper.normalize_address("[::1]:9090", 11434), "[::1]:9090")
        self.assertEqual(local_helper.normalize_address("http://127.0.0.1/v1", 8080), "127.0.0.1:80")
        self.assertEqual(local_helper.normalize_address("https://127.0.0.1/v1", 8080), "https://127.0.0.1:443")
        self.assertEqual(local_helper.normalize_address("http://[::1", 8080), "")


class SendTest(Temp):
    """Every local-helper send goes to http://127.0.0.1:<port>/v1/chat/completions of a listener that
    belongs to this account, checked on the connection; else nothing is sent."""

    def setUp(self):
        super().setUp()
        self.server = ModelServer('{"title": "T", "topics": [], "text": "done"}')
        self.addCleanup(self.server.close)
        # The test server's ephemeral port counts as a model-server port for plugin_ai.local_http.
        self.enterContext(mock.patch.dict(plugin_ai.LOCAL_PORTS, {"test": self.server.port}))
        self.candidate = local_helper.Candidate("llamacpp", "llama.cpp", self.server.port, "gemma")

    def helper(self):
        import smart_card
        return smart_card.Helper("local-helper", local_helper.label(self.candidate), local=True,
                                 candidate=self.candidate)

    def approve(self, topics=False):
        import reports_ctl
        key = reports_ctl.consent_id(self.candidate)
        self.settings[reports_ctl.APPROVED] = [key]
        if topics:
            self.settings[reports_ctl.TOPICS_HELPER] = key

    def test_a_report_reaches_our_own_server_and_gets_an_answer(self):
        import reports_ctl
        self.approve()
        answer = reports_ctl.ask_with(self.helper(), "LOG-ENTRIES")
        self.assertEqual(answer, '{"title": "T", "topics": [], "text": "done"}')
        (line, headers, body), = self.server.requests
        self.assertEqual(line, "POST /v1/chat/completions HTTP/1.1")
        self.assertEqual(headers["host"], f"127.0.0.1:{self.server.port}")
        self.assertEqual(body["model"], "gemma")
        self.assertIn("LOG-ENTRIES", body["messages"][-1]["content"])
        run = plugin_ai.runs()[-1]
        self.assertEqual((run["task"], run["agent"], run["ok"], run["input"]), ("reports", "llama.cpp", True, 12))

    def test_a_listener_of_another_account_receives_zero_bytes(self):
        import reports_ctl
        self.approve()
        # The first filter saw a listener of ours; the one that accepts the connection is someone else's
        # (simulated: this account's uid seen as another one's), so check_peer refuses before any byte.
        with mock.patch("plugin_ai.port_is_trusted", return_value=True), \
                mock.patch("os.getuid", return_value=os.getuid() + 1):
            with self.assertRaises(plugin_ai.AskError):
                reports_ctl.ask_with(self.helper(), "LOG-ENTRIES")
        self.assertTrue(self.server.closed.wait(5))
        self.assertEqual(self.server.connections, 1)
        self.assertEqual(bytes(self.server.received), b"")
        self.assertEqual(self.server.requests, [])

    def test_a_system_service_listener_receives_zero_bytes(self):
        import reports_ctl
        self.approve()
        # The socket that accepts the connection is owned by uid 0 (a system service, simulated): the
        # local helper sends only to a model server running under this user's own account.
        with mock.patch("plugin_ai.accepting_owners", return_value=[0]):
            with self.assertRaises(plugin_ai.AskError):
                reports_ctl.ask_with(self.helper(), "LOG-ENTRIES")
            with self.assertRaises(plugin_ai.AskError):
                local_helper.ask(self.candidate, "LOG-ENTRIES")
        self.assertTrue(self.server.closed.wait(5))
        self.assertEqual(bytes(self.server.received), b"")
        self.assertEqual(self.server.requests, [])

    def test_an_unapproved_server_gets_nothing(self):
        import reports_ctl
        with self.assertRaises(reports_ctl.ReportError) as raised:
            reports_ctl.ask_with(self.helper(), "LOG-ENTRIES")
        self.assertEqual(raised.exception.code, "not_approved")
        rows = [{"id": "a", "topic": None, "project": "p", "files": ["x.py"]}]
        self.assertIsNone(reports_ctl.classify_entries(rows, self.candidate))
        self.assertEqual(self.server.connections, 0)

    def test_no_agent_program_is_ever_started(self):
        import ai_helper
        import reports_ctl
        self.approve(topics=True)
        no = AssertionError("an agent program was started for the local helper")
        rows = [{"id": "a", "topic": None, "project": "p", "files": ["x.py"]}]
        with mock.patch("subprocess.Popen", side_effect=no), mock.patch("os.posix_spawn", side_effect=no), \
                mock.patch("ai_core.read_bounded_output", side_effect=no), \
                mock.patch("plugin_ai.run_bounded", side_effect=no):
            self.assertTrue(ai_helper.advise(self.candidate, "smart-card", "Q1"))
            ai_helper.advise_as_look_up(self.candidate)("llama.cpp", "setup-analysis", "Q2", {"type": "object"})
            reports_ctl.ask_with(self.helper(), "Q3")
            self.server.answer = '["editing"]'
            self.assertEqual(reports_ctl.classify_entries(rows, self.candidate), {"a": "editing"})
        self.assertEqual(len(self.server.requests), 4)
        self.assertTrue(all(line == "POST /v1/chat/completions HTTP/1.1" for line, _h, _b in self.server.requests))

    def test_consent_names_server_kind_port_and_model_and_old_ids_are_void(self):
        import reports_ctl
        key = reports_ctl.consent_id(self.candidate)
        self.assertTrue(key.startswith(reports_ctl.LOCAL_CONSENT))
        self.assertEqual(reports_ctl.consent_id(self.helper()), key)
        others = [local_helper.Candidate("ollama", "llama.cpp", self.server.port, "gemma"),
                  local_helper.Candidate("llamacpp", "llama.cpp", 8080, "gemma"),
                  local_helper.Candidate("llamacpp", "llama.cpp", self.server.port, "qwen")]
        self.assertEqual(len({key} | {reports_ctl.consent_id(c) for c in others}), 4)
        self.assertEqual(reports_ctl.consent_id(local_helper.Candidate("llamacpp", "x", 9999, "gemma")), "")
        old = ["local-helper-v2:" + "0" * 64, "local-helper:pi:llama-local:127.0.0.1:8080:gemma"]
        self.settings[reports_ctl.APPROVED] = old + ["claude"]
        self.assertEqual(reports_ctl.approved_ids(), ["claude"])
        self.assertEqual(reports_ctl.with_approval(self.helper(), True), ["claude", key])


class SettingsTest(Temp):
    def test_settings_list_only_model_servers(self):
        stub = types.ModuleType("gi")
        stub.require_version = lambda *a, **k: None
        repository = types.ModuleType("gi.repository")
        repository.__getattr__ = lambda name: mock.MagicMock(name=name)
        stub.repository = repository
        with mock.patch.dict(sys.modules, {"gi": stub, "gi.repository": repository}):
            sys.modules.pop("settings_pages", None)
            import settings_pages
            page = types.SimpleNamespace(
                agent_list=[types.SimpleNamespace(command="pi", installed=True)],
                inventory=types.SimpleNamespace(runtimes=[runtime(models=["gemma-4-12B"])]))
            owner = {"own": True}

            def trusted(port, *, own_only=False, **_kw):
                self.assertTrue(own_only)
                return owner["own"]
            with mock.patch("install_ctl.detect_gpu", return_value=types.SimpleNamespace(vram=24 * GB)), \
                    mock.patch("llm_engine.of", return_value=types.SimpleNamespace(
                        ports=(8080,), model_size=lambda _rt, _name: 8 * GB)), \
                    mock.patch("plugin_ai.port_is_trusted", side_effect=trusted):
                found, suggested = settings_pages.SettingsPages.local_helper_choices(page)
                # a server listening under another uid (a system service too) is not offered; the one
                # already chosen stays visible (it refuses at send time)
                owner["own"] = False
                self.assertEqual(settings_pages.SettingsPages.local_helper_choices(page), ([], None))
                self.settings["ai_local_helper"] = found[0].key
                self.assertEqual(settings_pages.SettingsPages.local_helper_choices(page)[0], found)
                owner["own"] = None          # nothing listens: offered on its usual port
                del self.settings["ai_local_helper"]
                self.assertEqual(settings_pages.SettingsPages.local_helper_choices(page)[0], found)
            sys.modules.pop("settings_pages", None)
        self.assertEqual([local_helper.label(c) for c in found], ["llama.cpp at 127.0.0.1:8080 · gemma-4-12B"])
        self.assertEqual(suggested, found[0])
        self.assertTrue(all(isinstance(c, local_helper.Candidate) and not hasattr(c, "provider") for c in found))


if __name__ == "__main__":
    unittest.main()
