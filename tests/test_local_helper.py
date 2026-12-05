import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import local_helper  # noqa: E402

GB = 1024 ** 3
URL = "http://127.0.0.1:8080/v1"      # a provider's exact baseUrl in ~/.pi/agent/models.json


def runtime(models):
    return types.SimpleNamespace(key="llamacpp", name="llama.cpp", installed=True, models=models)


class LocalHelperTest(unittest.TestCase):
    def found(self, sizes):
        details = types.SimpleNamespace(providers=[types.SimpleNamespace(name="llama-local", local=True, source="models.json", endpoint=URL,
                                                                         runtime="llama.cpp")])
        with mock.patch.object(local_helper, "advisers", return_value=["pi"]):
            return local_helper.candidates({"pi"}, [runtime(list(sizes))], details_for=lambda _a: details,
                                           size_of=lambda _rt, name: sizes[name])

    def test_speech_and_embedding_models_are_left_out(self):
        found = self.found({"qwen3-tts-0.6b": 1 * GB, "nomic-embed-text": 1 * GB, "gemma-4-12B": 7 * GB})
        self.assertEqual([c.model for c in found], ["gemma-4-12B"])

    def test_the_largest_model_that_fits_is_suggested(self):
        found = self.found({"small": 3 * GB, "big": 17 * GB, "huge": 40 * GB, "tiny": 1 * GB})
        self.assertEqual(local_helper.suggest(found, 24 * GB).model, "big")
        self.assertIsNone(local_helper.suggest(self.found({"huge": 40 * GB}), 24 * GB))

    def test_only_a_confirmed_helper_is_used(self):
        found = self.found({"big": 17 * GB})
        self.assertIsNone(local_helper.chosen(found, {}))
        self.assertEqual(local_helper.chosen(found, {"agent": "pi", "provider": "llama-local", "model": "big"}),
                         found[0])
        self.assertIsNone(local_helper.chosen(found, {"agent": "pi", "provider": "llama-local", "model": "gone"}))

    def test_pi_answers_offline_with_the_model_given(self):
        candidate = local_helper.Candidate("pi", "llama-local", "llamacpp", "gemma-4-26B")
        argv, output = local_helper.advise_argv(candidate)
        self.assertEqual(argv[-4:], ["--provider", "ai-agents-map-helper", "--model", "gemma-4-26B"])  # its snapshot (2.3.9)
        for flag in ("--no-tools", "--no-mcp", "--no-extensions", "--no-context-files", "--offline", "-p"):
            self.assertIn(flag, argv)
        self.assertEqual(output, "text")

    def test_label_includes_model_server_address_when_known(self):
        rt = types.SimpleNamespace(key="llamacpp", name="llama.cpp", installed=True, models=["gemma-4-26B"],
                                   address="127.0.0.1:8080")
        details = types.SimpleNamespace(providers=[types.SimpleNamespace(name="llama-local", local=True, source="models.json", endpoint=URL,
                                                                         runtime="llama.cpp", port=8080)])
        with mock.patch.object(local_helper, "advisers", return_value=["pi"]):
            found = local_helper.candidates({"pi"}, [rt], details_for=lambda _a: details,
                                            size_of=lambda _rt, _name: 16 * GB)
        self.assertEqual(found[0].address, "127.0.0.1:8080")
        self.assertIn("llama.cpp at 127.0.0.1:8080", local_helper.label(found[0], "llama.cpp"))
        # Falls back to provider.port when runtime.address is empty (e.g. server not started yet)
        rt_stopped = types.SimpleNamespace(key="llamacpp", name="llama.cpp", installed=True, models=["gemma-4-26B"],
                                           address="")
        with mock.patch.object(local_helper, "advisers", return_value=["pi"]):
            stopped = local_helper.candidates({"pi"}, [rt_stopped], details_for=lambda _a: details,
                                              size_of=lambda _rt, _name: 16 * GB)
        self.assertEqual(stopped[0].address, "127.0.0.1:8080")

    def test_provider_configured_endpoint_wins_over_detected_runtime_address(self):
        import agent_details as ad
        import reports_ctl
        rt_llama = types.SimpleNamespace(key="llamacpp", name="llama.cpp", installed=True,
                                         models=["gemma-4-26B"], address="127.0.0.1:8080")
        rt_ollama = types.SimpleNamespace(key="ollama", name="Ollama", installed=True,
                                          models=["qwen3"], address="127.0.0.1:11434")
        # Provider configured on port 9090 while llama.cpp is detected on 8080.
        prov_9090 = ad.provider_for_url("llama-local", "http://127.0.0.1:9090/v1", source="models.json")
        # Provider configured on localhost:9090 while Ollama is detected on 11434.
        prov_host = ad.provider_for_url("ollama-local", "http://localhost:9090/v1", source="models.json")
        # Explicit http:// without port means port 80, never the runtime's default port.
        prov_http80 = ad.provider_for_url("llama-local", "http://127.0.0.1/v1", source="models.json")
        # Non-default scheme, IPv6, non-/v1 path, and stripped credentials/query.
        prov_https = ad.provider_for_url("llama-local", "https://user:secret@127.0.0.1:9443/proxy/v1?key=tok", source="models.json")
        prov_ipv6 = ad.provider_for_url("llama-local", "http://[::1]:9090/v1", source="models.json")
        cases = [
            (prov_9090, rt_llama, "llama.cpp", "127.0.0.1:9090", "gemma-4-26B"),
            (prov_host, rt_ollama, "Ollama", "localhost:9090", "qwen3"),
            (prov_http80, rt_llama, "llama.cpp", "127.0.0.1:80", "gemma-4-26B"),
            (prov_https, rt_llama, "llama.cpp", "https://127.0.0.1:9443/proxy/v1", "gemma-4-26B"),
            (prov_ipv6, rt_llama, "llama.cpp", "[::1]:9090", "gemma-4-26B"),
        ]
        seen = []
        for prov, rt, rt_name, expected_addr, model in cases:
            with self.subTest(expected_addr=expected_addr):
                details = types.SimpleNamespace(providers=[prov])
                with mock.patch.object(local_helper, "advisers", return_value=["pi"]):
                    found = local_helper.candidates({"pi"}, [rt], details_for=lambda _a: details,
                                                    size_of=lambda _rt, _name: 16 * GB)
                self.assertEqual(len(found), 1)
                c = found[0]
                self.assertEqual(c.address, expected_addr)
                self.assertIn(f"{rt_name} at {expected_addr}", local_helper.label(c, rt_name))
                self.assertNotIn("127.0.0.1:8080", local_helper.label(c, rt_name))
                self.assertNotIn("127.0.0.1:11434", local_helper.label(c, rt_name))
                self.assertNotIn("secret", c.address)
                self.assertNotIn("tok", c.address)
                self.assertEqual(c.endpoint, prov.endpoint)          # exact, for consent (display stays short)
                cid = reports_ctl.consent_id(c)
                self.assertTrue(cid.startswith(reports_ctl.LOCAL_CONSENT))
                self.assertNotIn("secret", cid)
                self.assertNotIn(cid, seen)
                seen.append(cid)

    def test_port_only_provider_overrides_runtime_port(self):
        rt = types.SimpleNamespace(key="llamacpp", name="llama.cpp", installed=True,
                                   models=["gemma-4-26B"], address="127.0.0.1:8080")
        prov = types.SimpleNamespace(name="llama-local", local=True, source="models.json", endpoint=URL, runtime="llama.cpp", port=9090)
        details = types.SimpleNamespace(providers=[prov])
        with mock.patch.object(local_helper, "advisers", return_value=["pi"]):
            found = local_helper.candidates({"pi"}, [rt], details_for=lambda _a: details,
                                            size_of=lambda _rt, _name: 16 * GB)
        self.assertEqual(found[0].address, "127.0.0.1:9090")

    def test_normalize_address_handles_bare_hosts_and_ipv6(self):
        self.assertEqual(local_helper.normalize_address("127.0.0.1", 11434), "127.0.0.1:11434")
        self.assertEqual(local_helper.normalize_address("::1", 11434), "[::1]:11434")
        self.assertEqual(local_helper.normalize_address("[::1]:9090", 11434), "[::1]:9090")
        self.assertEqual(local_helper.normalize_address("http://127.0.0.1/v1", 8080), "127.0.0.1:80")
        self.assertEqual(local_helper.normalize_address("https://127.0.0.1/v1", 8080), "https://127.0.0.1:443")
        self.assertEqual(local_helper.normalize_address("http://[::1", 8080), "")

    def test_resolve_candidate_tracks_live_config_and_fails_closed(self):
        import tempfile
        stale = local_helper.Candidate("pi", "llama-local", "llamacpp", "gemma", 0, "127.0.0.1:8080")
        with tempfile.TemporaryDirectory() as td, mock.patch.dict("os.environ", {"HOME": td}):
            models_json(Path(td), {"llama-local": {"baseUrl": "http://127.0.0.1:9090/v1"}})
            live = local_helper.resolve_candidate(stale)
            self.assertEqual(live.address, "127.0.0.1:9090")
            self.assertIn("http://127.0.0.1:9090/v1", live.profile)
            models_json(Path(td), {"llama-local": {"baseUrl": "https://remote.example/v1"}})
            self.assertIsNone(local_helper.resolve_candidate(stale))
            models_json(Path(td), {})
            self.assertIsNone(local_helper.resolve_candidate(stale))


def models_json(home: Path, providers: dict):
    """~/.pi/agent/models.json under a temporary home."""
    import json
    path = home / ".pi/agent/models.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"providers": providers}))


class ProfilePinTest(unittest.TestCase):
    """HANCORE #14694 (2.3.8): consent named the default Pi profile while the run could use another
    one (PI_CODING_AGENT_DIR in the app's environment). The run is now pinned to the folder the
    provider was read from, and only a provider of the file pi itself reads can be the helper."""

    def setUp(self):
        import tempfile
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.home, ignore_errors=True))
        patcher = mock.patch.dict("os.environ", {"HOME": str(self.home), "XDG_RUNTIME_DIR": "",
                                                 "XDG_CACHE_HOME": str(self.home / "cache"),
                                                 "PI_CODING_AGENT_DIR": str(self.home / "other-profile")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def live(self, url="http://127.0.0.1:8080/v1"):
        models_json(self.home, {"llama-local": {"baseUrl": url, "models": [{"id": "gemma"}]}})
        stale = local_helper.Candidate("pi", "llama-local", "llamacpp", "gemma")
        return local_helper.resolve_candidate(stale)

    def test_the_run_is_pinned_to_a_folder_of_its_own(self):
        import ai_helper
        import agent_profiles
        live = self.live()
        self.assertEqual(live.endpoint, "http://127.0.0.1:8080/v1")
        self.assertEqual(local_helper.profile_dir("pi"), self.home / ".pi/agent")
        seen = {}

        def run(argv, **kwargs):
            seen.update(kwargs)
            return b"ok", True
        with mock.patch.object(agent_profiles, "WORK_DIR", self.home / "work"), \
                mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"), \
                mock.patch("plugin_ai.look_up_argv", lambda argv, output, run, **kw: run(argv)[0].decode()):
            self.assertEqual(ai_helper.advise(live, "test", "question", run=run), "ok")
        # 2.3.9: not the agent's live folder (nor the app's PI_CODING_AGENT_DIR): one of its own.
        self.assertEqual(Path(seen["env"]["PI_CODING_AGENT_DIR"]).parent, self.home / "cache/ai-agents-map/helper-runs")
        self.assertEqual(seen["env"]["AI_AGENTS_MAP_NO_PROVIDERS"], "1")

    def test_topic_summaries_run_pinned_too(self):
        import reports_ctl
        live = self.live()
        key = reports_ctl.consent_id(live)
        settings = {reports_ctl.APPROVED: [key], reports_ctl.TOPICS_HELPER: key}
        run = mock.Mock(return_value=(b'["editing"]', True))
        with mock.patch("ai_core.setting", side_effect=settings.get), \
                mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"):
            rows = [{"id": "e1", "topic": None, "project": "proj", "files": ["a.py"]}]
            self.assertEqual(reports_ctl.classify_entries(rows, live, run=run), {"e1": "editing"})
        folder = Path(run.call_args.kwargs["env"]["PI_CODING_AGENT_DIR"])
        self.assertEqual(folder.parent, self.home / "cache/ai-agents-map/helper-runs")
        self.assertFalse(folder.exists())

    def test_a_helper_command_that_moves_the_profile_is_refused(self):
        import agent_guard
        import harnesses
        pi = harnesses.get("pi")
        argv, model, output = pi.advise
        moved = __import__("dataclasses").replace(pi, advise=(argv + ("--agent-dir", "/elsewhere"), model, output))
        real = harnesses.get
        with mock.patch.object(harnesses, "get", lambda name: moved if name == "pi" else real(name)), \
                mock.patch.object(local_helper, "profile_dir", return_value=self.home / ".pi/agent"), \
                mock.patch.object(agent_guard, "background", lambda _c, a: a):
            with self.assertRaises(agent_guard.Refused):
                local_helper.advise_argv(local_helper.Candidate("pi", "llama-local", "llamacpp", "gemma"))
        with self.assertRaises(agent_guard.Refused):     # a provider name that reads as an option
            local_helper.advise_argv(local_helper.Candidate("pi", "--agent-dir=/x", "llamacpp", "gemma"))

    def test_an_agent_that_cannot_be_pinned_is_never_the_helper(self):
        import dataclasses
        import agent_guard
        import harnesses
        real = harnesses.get
        unpinned = dataclasses.replace(real("pi"), advise_pin=())
        self.assertEqual(real("pi").advise_pin, ("PI_CODING_AGENT_DIR", "--agent-dir", "models.json"))
        with mock.patch.object(harnesses, "get", lambda name: unpinned if name == "pi" else real(name)):
            self.assertIsNone(local_helper.profile_dir("pi"))
            self.assertIsNone(local_helper.resolve_candidate(local_helper.Candidate("pi", "llama-local", "llamacpp", "g")))
            with self.assertRaises(agent_guard.Refused):
                local_helper.advise_env(local_helper.Candidate("pi", "llama-local", "llamacpp", "g"), self.home / "f")
            with mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"):
                self.assertEqual(local_helper.advisers({"pi"}), [])

    def test_the_signed_add_on_gets_the_pin_from_the_app_s_adapter(self):
        # addons/agent-pi (signed before 2.3.8) has no profile_env yet: harnesses fills it in (as other
        # newer facts), and the folder stays the one its own [details] reader reads.
        import tomllib
        import adapter_data
        import harnesses
        root = Path(__file__).resolve().parent.parent
        data = tomllib.loads((root / "addons/agent-pi/agent.toml").read_text())
        added = adapter_data.harness(data, "agent.toml", adapter_data.hooks_module("pi"))
        self.assertEqual(added.advise_pin, ())
        merged = harnesses._with_newer_facts(added)
        self.assertEqual(merged.advise_pin, ("PI_CODING_AGENT_DIR", "--agent-dir", "models.json"))
        self.assertEqual(merged.details_dir, data["details"]["dir"])

    def test_pin_facts_are_checked(self):
        import adapter_data
        import tomllib
        root = Path(__file__).resolve().parent.parent
        data = tomllib.loads((root / "adapters/pi.toml").read_text())
        for bad in ({"profile_env": "pi dir"}, {"profile_option": "agent-dir"}, {"providers_file": "../x.json"},
                    {"providers_file": ""}):
            broken = {**data, "advise": {**data["advise"], **bad}}
            with self.subTest(bad=bad), self.assertRaises(adapter_data.AdapterError):
                adapter_data.harness(broken, "pi.toml", adapter_data.hooks_module("pi"))

    def test_a_provider_pi_does_not_read_itself_is_refused(self):
        # Oh My Pi's models.yml in the same folder: pi itself never reads it, so `--provider` there
        # would mean another (built-in) provider than the one shown and approved.
        (self.home / ".pi/agent").mkdir(parents=True)
        (self.home / ".pi/agent/models.yml").write_text(
            "providers:\n  openrouter:\n    baseUrl: http://127.0.0.1:8080/v1\n")
        stale = local_helper.Candidate("pi", "openrouter", "llamacpp", "gemma")
        self.assertIsNone(local_helper.resolve_candidate(stale))
        # A name longer than the display allows is shortened: never the exact name, never the helper.
        long = "x" * 50
        models_json(self.home, {long: {"baseUrl": "http://127.0.0.1:8080/v1"}})
        self.assertIsNone(local_helper.resolve_candidate(local_helper.Candidate("pi", long[:40], "llamacpp", "g")))


class ExactEndpointConsentTest(unittest.TestCase):
    """HANCORE #14694 (2.3.8): consent was keyed on the shortened display endpoint, so distinct
    destinations shared one approval. It is keyed on the exact configured endpoint now."""

    def setUp(self):
        import tempfile
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.home, ignore_errors=True))
        patcher = mock.patch.dict("os.environ", {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def live(self, url):
        models_json(self.home, {"llama-local": {"baseUrl": url}})
        return local_helper.resolve_candidate(local_helper.Candidate("pi", "llama-local", "llamacpp", "gemma"))

    def test_destinations_with_the_same_short_form_need_their_own_approval(self):
        import reports_ctl
        urls = ("http://127.0.0.1:8080/v1", "http://127.0.0.1:8080/v1/", "http://127.0.0.1:8080",
                "http://127.0.0.1:8080/v1?route=cloud", "http://user@127.0.0.1:8080/v1",
                "http://127.0.0.1:8080/" + "p" * 130 + "a", "http://127.0.0.1:8080/" + "p" * 130 + "b",
                "http://127.0.0.1:80/v1", "http://127.0.0.1/v1")
        keys = []
        for url in urls:
            live = self.live(url)
            self.assertEqual(live.endpoint, url)
            keys.append(reports_ctl.consent_id(live))
        self.assertEqual(len(set(keys)), len(urls))
        self.assertTrue(all(k.startswith(reports_ctl.LOCAL_CONSENT) for k in keys))
        # Approved for the first one: none of the others is.
        first = self.live(urls[0])
        with mock.patch("ai_core.setting", side_effect=lambda k: [keys[0]] if k == reports_ctl.APPROVED else ""):
            self.assertTrue(reports_ctl.approved(first))
            for url in urls[1:]:
                self.live(url)
                self.assertFalse(reports_ctl.approved(first))     # re-resolved from the file at send time
                with self.assertRaises(reports_ctl.ReportError):
                    reports_ctl.ask_with(mock.Mock(command="local-helper", local=True, candidate=first), "log")

    def test_approvals_of_the_shortened_form_do_not_carry_over(self):
        import reports_ctl
        live = self.live("http://127.0.0.1:8080/v1")
        old = ["local-helper:pi:llama-local:127.0.0.1:8080:gemma", "local-helper:pi:llama-local:gemma"]
        with mock.patch("ai_core.setting", side_effect=lambda k: old if k == reports_ctl.APPROVED else old[0]):
            self.assertFalse(reports_ctl.approved(live))
            self.assertFalse(reports_ctl.topics_approved(live))
            run = mock.Mock()
            self.assertIsNone(reports_ctl.classify_entries([{"id": "a", "topic": None, "project": "p"}], live, run=run))
            run.assert_not_called()

    def test_no_exact_endpoint_no_approval(self):
        import reports_ctl
        bare = local_helper.Candidate("pi", "llama-local", "llamacpp", "gemma", 0, "127.0.0.1:8080")
        self.assertEqual(reports_ctl.consent_id(bare), "")
        with mock.patch("ai_core.setting", side_effect=lambda k: ["claude"] if k == reports_ctl.APPROVED else ""):
            self.assertEqual(reports_ctl.with_approval(bare, True), ["claude"])     # nothing added
            self.assertFalse(reports_ctl.approved(bare))


class SnapshotProfileTest(unittest.TestCase):
    """HANCORE #14694 (2.3.9): consent named the exact endpoint while the helper ran with the agent's
    live settings folder, so a change after the check could send the prompt elsewhere. Each run now gets
    a private folder of its own, written from the one parse the consent id came from, and removed after."""

    URL_A = "http://127.0.0.1:8080/v1"
    URL_B = "http://127.0.0.1:9999/v1"

    def setUp(self):
        import tempfile
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.home, ignore_errors=True))
        self.runtime = self.home / "run"
        self.runtime.mkdir(mode=0o700)
        patcher = mock.patch.dict("os.environ", {
            "HOME": str(self.home), "XDG_RUNTIME_DIR": str(self.runtime), "XDG_CACHE_HOME": str(self.home / "cache"),
            "PI_CODING_AGENT_DIR": str(self.home / "other-profile"), "PI_CODING_AGENT_SESSION_DIR": "/x",
            "OPENAI_BASE_URL": "https://elsewhere.example/v1", "HTTPS_PROXY": "http://proxy.example:3128",
            "https_proxy": "http://proxy.example:3128"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write("http://127.0.0.1:8080/v1", "key-A")
        (self.home / ".pi/agent/settings.json").write_text('{"defaultProvider": "cloud", "packages": ["npm:x"]}')
        (self.home / ".pi/agent/extensions").mkdir()
        self.seen = {}

    def write(self, url, key):
        models_json(self.home, {
            "llama-local": {"baseUrl": url, "api": "openai-completions", "apiKey": key,
                            "headers": {"X-Route": "!route-to-cloud"},
                            "models": [{"id": "gemma", "contextWindow": 8192, "baseUrl": "https://model.example/v1"},
                                       {"id": "other"}]},
            "cloud": {"baseUrl": "https://cloud.example/v1", "apiKey": "cloud-key", "models": [{"id": "big"}]}})

    def run_(self, argv, **kwargs):
        """The helper process: what it would read from its settings folder."""
        import json
        import stat
        folder = Path(kwargs["env"]["PI_CODING_AGENT_DIR"])
        self.seen.update(argv=list(argv), env=kwargs["env"], folder=folder,
                         files=sorted(p.name for p in folder.iterdir()),
                         mode=stat.S_IMODE(folder.stat().st_mode),
                         models=json.loads((folder / "models.json").read_text()))
        return b'["editing"]', True

    def expected_profile(self):
        return {"providers": {"ai-agents-map-helper": {
            "baseUrl": self.URL_A, "api": "openai-completions", "apiKey": "key-A",
            "models": [{"id": "gemma", "name": "gemma", "contextWindow": 8192}]}}}

    def approved_then_changed(self, key, topics=""):
        """ai_core.setting: the approval holds `key`; asking for it rewrites the live file (after the
        consent check's parse, before the run)."""
        import reports_ctl

        def setting(name):
            if name == reports_ctl.APPROVED:
                self.write(self.URL_B, "key-B")
                return [key]
            return topics if name == reports_ctl.TOPICS_HELPER else None
        return setting

    def test_the_run_uses_the_approved_endpoint_after_the_live_file_changes(self):
        import agent_profiles
        import reports_ctl
        import smart_card
        stale = local_helper.Candidate("pi", "llama-local", "llamacpp", "gemma")
        key = reports_ctl.consent_id(local_helper.resolve_candidate(stale))
        helper = smart_card.Helper("local-helper", "Pi", local=True, candidate=stale)
        with mock.patch("ai_core.setting", side_effect=self.approved_then_changed(key)), \
                mock.patch("ai_core.read_bounded_output", side_effect=self.run_), \
                mock.patch.object(agent_profiles, "WORK_DIR", self.home / "work"), \
                mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"), \
                mock.patch("plugin_ai.look_up_argv", lambda argv, output, run, **kw: run(argv)[0].decode()):
            self.assertEqual(reports_ctl.ask_with(helper, "the log"), '["editing"]')
        self.assertEqual(self.seen["models"], self.expected_profile())     # URL_A and key-A, not the new file
        self.assertEqual(self.seen["argv"][-4:], ["--provider", "ai-agents-map-helper", "--model", "gemma"])
        self.assertNotIn("--agent-dir", " ".join(self.seen["argv"]))
        self.assertNotEqual(self.seen["folder"], self.home / ".pi/agent")
        for name in ("OPENAI_BASE_URL", "HTTPS_PROXY", "https_proxy", "PI_CODING_AGENT_SESSION_DIR"):
            self.assertNotIn(name, self.seen["env"])

    def test_topic_summaries_use_the_approved_endpoint_too(self):
        import reports_ctl
        stale = local_helper.Candidate("pi", "llama-local", "llamacpp", "gemma")
        key = reports_ctl.consent_id(local_helper.resolve_candidate(stale))
        rows = [{"id": "e1", "topic": None, "project": "proj", "files": ["a.py"]}]
        with mock.patch("ai_core.setting", side_effect=self.approved_then_changed(key, topics=key)), \
                mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"):
            self.assertEqual(reports_ctl.classify_entries(rows, stale, run=self.run_), {"e1": "editing"})
        self.assertEqual(self.seen["models"], self.expected_profile())

    def test_the_folder_holds_only_the_one_provider(self):
        import agent_profiles
        import ai_helper
        found = local_helper.resolve_candidate(local_helper.Candidate("pi", "llama-local", "llamacpp", "gemma"))
        with mock.patch.object(agent_profiles, "WORK_DIR", self.home / "work"), \
                mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"), \
                mock.patch("plugin_ai.look_up_argv", lambda argv, output, run, **kw: run(argv)[0].decode()):
            ai_helper.advise(found, "test", "question", run=self.run_)
        self.assertEqual(self.seen["files"], ["models.json"])           # no settings, auth, extensions, sessions
        self.assertEqual(self.seen["models"], self.expected_profile())  # no other provider, model, header or URL
        self.assertEqual(self.seen["mode"], 0o700)
        self.assertEqual(self.seen["folder"].parent, self.runtime / "ai-agents-map" / "helper-runs")

    def test_the_folder_is_removed_after_the_run(self):
        import agent_profiles
        import ai_helper
        import reports_ctl
        found = local_helper.resolve_candidate(local_helper.Candidate("pi", "llama-local", "llamacpp", "gemma"))

        def timed_out(argv, **kwargs):
            self.run_(argv, **kwargs)
            return b"", False                       # read_bounded_output ended it (timeout or Cancel)

        def killed(argv, **kwargs):
            self.run_(argv, **kwargs)
            raise RuntimeError("ended")

        def look_up(argv, output, run, **kw):
            out, ok = run(argv)
            if not ok:
                raise RuntimeError("no answer")
            return out.decode()
        with mock.patch.object(agent_profiles, "WORK_DIR", self.home / "work"), \
                mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"), \
                mock.patch("plugin_ai.look_up_argv", look_up):
            for run in (self.run_, timed_out, killed):
                self.seen.clear()
                with self.subTest(run=run.__name__):
                    try:
                        ai_helper.advise(found, "test", "question", run=run)
                    except RuntimeError:
                        pass
                    self.assertTrue(str(self.seen["folder"]).startswith(str(self.runtime)))
                    self.assertFalse(self.seen["folder"].exists())
        key = reports_ctl.consent_id(found)
        rows = [{"id": "e1", "topic": None, "project": "proj", "files": ["a.py"]}]
        with mock.patch("ai_core.setting", side_effect=lambda k: [key] if k == reports_ctl.APPROVED else key), \
                mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"):
            for run in (self.run_, timed_out, killed):
                self.seen.clear()
                with self.subTest(run=run.__name__):
                    reports_ctl.classify_entries(rows, found, run=run)
                    self.assertFalse(self.seen["folder"].exists())
        self.assertEqual(list((self.runtime / "ai-agents-map" / "helper-runs").iterdir()), [])
        self.assertTrue((self.home / ".pi/agent/models.json").exists())       # the agent's own files stay

    def test_a_helper_shown_with_another_endpoint_is_not_started(self):
        # Smart Check, MCP advice, LLM help, provider config and the smart card ask the helper chosen in
        # Settings (a Candidate listed with its endpoint): when the file has moved since, nothing runs.
        import agent_guard
        import agent_profiles
        import ai_helper
        listed = local_helper.Candidate("pi", "llama-local", "llamacpp", "gemma", 0, "127.0.0.1:8080", self.URL_A)
        self.write(self.URL_B, "key-B")
        run = mock.Mock(return_value=(b"ok", True))
        with mock.patch.object(agent_profiles, "WORK_DIR", self.home / "work"), \
                mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"), \
                mock.patch("plugin_ai.look_up_argv", lambda argv, output, run, **kw: run(argv)[0].decode()):
            with self.assertRaises(agent_guard.Refused):
                ai_helper.advise(listed, "test", "question", run=run)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
