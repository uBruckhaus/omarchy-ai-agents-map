import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import local_helper  # noqa: E402

GB = 1024 ** 3


def runtime(models):
    return types.SimpleNamespace(key="llamacpp", name="llama.cpp", installed=True, models=models)


class LocalHelperTest(unittest.TestCase):
    def found(self, sizes):
        details = types.SimpleNamespace(providers=[types.SimpleNamespace(name="llama-local", local=True,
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
        details = types.SimpleNamespace(providers=[types.SimpleNamespace(name="llama-local", local=True,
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
        prov_9090 = ad.provider_for_url("llama-local", "http://127.0.0.1:9090/v1")
        # Provider configured on localhost:9090 while Ollama is detected on 11434.
        prov_host = ad.provider_for_url("ollama-local", "http://localhost:9090/v1")
        # Explicit http:// without port means port 80, never the runtime's default port.
        prov_http80 = ad.provider_for_url("llama-local", "http://127.0.0.1/v1")
        # Non-default scheme, IPv6, non-/v1 path, and stripped credentials/query.
        prov_https = ad.provider_for_url("llama-local", "https://user:secret@127.0.0.1:9443/proxy/v1?key=tok")
        prov_ipv6 = ad.provider_for_url("llama-local", "http://[::1]:9090/v1")
        cases = [
            (prov_9090, rt_llama, "llama.cpp", "127.0.0.1:9090", "gemma-4-26B"),
            (prov_host, rt_ollama, "Ollama", "localhost:9090", "qwen3"),
            (prov_http80, rt_llama, "llama.cpp", "127.0.0.1:80", "gemma-4-26B"),
            (prov_https, rt_llama, "llama.cpp", "https://127.0.0.1:9443/proxy/v1", "gemma-4-26B"),
            (prov_ipv6, rt_llama, "llama.cpp", "[::1]:9090", "gemma-4-26B"),
        ]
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
                cid = reports_ctl.consent_id(c)
                self.assertEqual(cid, f"local-helper:pi:{prov.name}:{expected_addr}:{model}")

    def test_port_only_provider_overrides_runtime_port(self):
        rt = types.SimpleNamespace(key="llamacpp", name="llama.cpp", installed=True,
                                   models=["gemma-4-26B"], address="127.0.0.1:8080")
        prov = types.SimpleNamespace(name="llama-local", local=True, runtime="llama.cpp", port=9090)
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
        moved = types.SimpleNamespace(providers=[ad.provider_for_url("llama-local", "http://127.0.0.1:9090/v1")])
        live = local_helper.resolve_candidate(stale, details_for=lambda _a: moved)
        self.assertEqual(live.address, "127.0.0.1:9090")
        remote = types.SimpleNamespace(providers=[ad.provider_for_url("llama-local", "https://remote.example/v1")])
        self.assertIsNone(local_helper.resolve_candidate(stale, details_for=lambda _a: remote))
        gone = types.SimpleNamespace(providers=[])
        self.assertIsNone(local_helper.resolve_candidate(stale, details_for=lambda _a: gone))


if __name__ == "__main__":
    unittest.main()
