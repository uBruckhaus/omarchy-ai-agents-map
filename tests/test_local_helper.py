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
        self.assertEqual(argv[-4:], ["--provider", "llama-local", "--model", "gemma-4-26B"])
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
        import agent_details as ad
        stale = local_helper.Candidate("pi", "llama-local", "llamacpp", "gemma", 0, "127.0.0.1:8080")
        moved = types.SimpleNamespace(providers=[ad.provider_for_url("llama-local", "http://127.0.0.1:9090/v1", source="models.json")])
        live = local_helper.resolve_candidate(stale, details_for=lambda _a: moved)
        self.assertEqual(live.address, "127.0.0.1:9090")
        remote = types.SimpleNamespace(providers=[ad.provider_for_url("llama-local", "https://remote.example/v1", source="models.json")])
        self.assertIsNone(local_helper.resolve_candidate(stale, details_for=lambda _a: remote))
        gone = types.SimpleNamespace(providers=[])
        self.assertIsNone(local_helper.resolve_candidate(stale, details_for=lambda _a: gone))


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
        patcher = mock.patch.dict("os.environ", {"HOME": str(self.home),
                                                 "PI_CODING_AGENT_DIR": str(self.home / "other-profile")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def live(self, url="http://127.0.0.1:8080/v1"):
        models_json(self.home, {"llama-local": {"baseUrl": url, "models": [{"id": "gemma"}]}})
        stale = local_helper.Candidate("pi", "llama-local", "llamacpp", "gemma")
        return local_helper.resolve_candidate(stale)

    def test_the_run_is_pinned_to_the_folder_the_provider_was_read_from(self):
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
        self.assertEqual(seen["env"]["PI_CODING_AGENT_DIR"], str(self.home / ".pi/agent"))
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
        self.assertEqual(run.call_args.kwargs["env"]["PI_CODING_AGENT_DIR"], str(self.home / ".pi/agent"))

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
                local_helper.advise_env(local_helper.Candidate("pi", "llama-local", "llamacpp", "g"))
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


if __name__ == "__main__":
    unittest.main()
