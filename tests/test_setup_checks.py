"""Private fixtures only. No account, model, installer or personal history."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import agent_activity
import llama_tune
import provider_trials as checks
import setup_service as service


class Checks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_signed_desktop_apps_and_shared_launcher(self):
        import addons
        for key in ("chatgpt", "claude-desktop"):
            folder = Path(__file__).resolve().parents[1] / "addons" / f"agent-{key}"
            self.assertEqual(addons.verify(folder).state, "verified")
        path = self.root / "chatgpt.desktop"
        path.write_text("[Desktop Entry]")
        with mock.patch.object(Path, "stat", return_value=mock.Mock(st_uid=0, st_mode=0o100644)):
            with mock.patch.object(Path, "is_file", lambda p: p == path):
                self.assertEqual(checks.desktop_entry("codex", self.root), (path, "chatgpt"))
        self.assertEqual(checks.desktop_entry("claude", self.root), (None, "claude"))

    def test_mise_repair_is_pinned_and_conflicting_program_refused(self):
        folder = self.root / "mise-data/installs/pi/1.2.3/bin"
        folder.mkdir(parents=True)
        for f in (folder / "pi", self.root / "mise"):
            f.write_text("#!/bin/sh\n")
            f.chmod(0o700)
        with mock.patch.dict(os.environ, {"MISE_DATA_DIR": str(self.root / "mise-data"), "PATH": f"{folder}:{self.root}"}):
            plan = checks.mise_plan("pi", True)
            self.assertEqual(plan[0][-1], "pi@1.2.3")
            self.assertIn("--force", plan[0])
            self.assertEqual(plan[4], str(self.root / "mise-data"))
            with mock.patch.object(checks, "program", return_value="/usr/bin/false"):
                with self.assertRaises(ValueError):
                    checks.mise_plan("pi", True)

    def test_long_rollout_completion_replacement_stale_and_links(self):
        file = self.root / "sample.jsonl"
        reader = agent_activity.TurnReader()
        start = b'{"type":"task_started"}\n'
        file.write_bytes(start + b" " * 100000)
        now = time.time()
        self.assertTrue(reader.active(file, now))
        self.assertTrue(reader.recent(self.root, now))
        with mock.patch("os.pread", side_effect=AssertionError):
            self.assertTrue(reader.active(file, now))
        with file.open("ab") as out:
            out.write(b'{"type":"task_complete"}\n' + b" " * 80000)
        self.assertFalse(reader.active(file, now))
        file.write_bytes(start)
        self.assertTrue(reader.active(file, now))
        self.assertFalse(reader.active(file, now + 1900))
        file.write_bytes(start + b'{"type":"turn_aborted"}')
        self.assertFalse(reader.active(file, now))
        link = self.root / "link.jsonl"
        link.symlink_to(file)
        file.write_bytes(start)
        self.assertFalse(reader.active(link, now))
        reader.remaining = 0
        self.assertFalse(reader.active(file, now))

    def test_current_codex_session_without_descriptor(self):
        root = self.root / "sessions"
        folder = root / "2026/12/31"
        folder.mkdir(parents=True)
        session = folder / "test.jsonl"
        session.write_bytes(b'{"type":"task_started"}\n' + b" " * 120000)
        with mock.patch("agent_details.activity", return_value=(str(root),)):
            self.assertEqual(agent_activity.Activity().working({"codex": [100]}, proc=str(self.root),
                                                              wall=time.time()+45), {"codex"})

    @mock.patch("provider_trials.program", return_value="/usr/bin/false")
    def test_levels_and_single_use(self, _program):
        for command in ("codex", "claude", "agy"):
            for level, value in checks.LEVELS.items():
                preview = checks.trial_command(command, level)
                self.assertIn(value, " ".join(preview[0]))
                self.assertNotIn(checks.first_agent.TEST_PROMPT, preview[0])
                self.assertTrue(preview[1])
                trial = checks.Trial(command, level, preview)
                answer = b'{"event":"result","result":{"status":"SUCCESS","response":"OK"}}' if command == "agy" else b"OK"
                with mock.patch("ai_core.read_bounded_output", return_value=(answer, True)) as run:
                    self.assertEqual(trial.run(), "OK")
                    with self.assertRaises(ValueError):
                        trial.run()
                    run.assert_called_once()
                    self.assertFalse(Path(run.call_args.kwargs["cwd"]).exists())
            with self.assertRaises(ValueError):
                checks.trial_command(command, "max")

    def test_stale_review_refused(self):
        with mock.patch("provider_trials.program", return_value="/usr/bin/false"):
            trial = checks.Trial("codex", "quick", checks.trial_command("codex", "quick"))
        with mock.patch("provider_trials.program", return_value="/usr/bin/true"), mock.patch("ai_core.read_bounded_output") as run:
            with self.assertRaises(ValueError):
                trial.run()
            run.assert_not_called()

    @mock.patch("provider_trials.program", return_value="/usr/bin/false")
    def test_private_cli(self, _program):
        for command in ("codex", "claude"):
            home = self.root / command
            home.mkdir()
            with mock.patch.dict(os.environ, {"HTTP_PROXY": "unused", "OPENAI_API_KEY": "unused"}):
                argv, env = checks.local_session(command, "fixture:local", home)
                self.assertEqual(argv[-1], "fixture:local")
                self.assertIn(f"HOME={home}", env)
                self.assertNotIn("unused", str(env))
                self.assertIn("OLLAMA_HOST=127.0.0.1:11434", env)
            for name in ("bad", "--test:tag", "host/../x:y", "abc:cloud"):
                with self.assertRaises(ValueError):
                    checks.local_session(command, name, home)

    def test_only_allowed_worker_routes_and_separate_history(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            self.assertTrue(service.environment()["XDG_CONFIG_HOME"].startswith(str(self.root)))
            with self.assertRaises(ValueError):
                service.request("connections.apply", {})
            with mock.patch.dict(os.environ, {"AI_AGENTS_MAP_CORE": "/usr/bin/false", "API_TOKEN": "fixture"}):
                self.assertNotIn("API_TOKEN", service.environment())
                self.assertEqual(service.executable(), str(service.WORKER))

    def test_modified_worker_and_link_refused(self):
        path = self.root / "maprisma-core"
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o700)
        with mock.patch.object(service, "WORKER", path):
            with self.assertRaises(ValueError):
                service.executable()
            path.unlink()
            path.symlink_to(Path(service.__file__).parent / "worker/maprisma-core")
            with self.assertRaises(ValueError):
                service.executable()

    def test_bundled_history_no_desktop_and_cancellation(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.root), "PATH": "/usr/bin"}, clear=True):
            params = {"key": "ollama", "agent": "pi", "model": "sample:local"}
            self.assertEqual(service.request("models.scenarios", params)["entries"], [])
            with self.assertRaises(ValueError):
                service.request("models.scenarios", dict(params, path="/tmp"))
            stop = threading.Event()
            stop.set()
            with self.assertRaises(RuntimeError):
                service.request("models.benchmark", {}, stop)

    def test_cancel_stops_worker_children_and_cleans_relay(self):
        import sys
        marker = self.root / "child"
        stub = self.root / "checker"
        stub.write_text(f"""#!{sys.executable}
import os,subprocess,time
child = subprocess.Popen(['/usr/bin/sleep','30'])
with open({str(marker)!r},'w') as f:
    print(child.pid,os.environ['AI_AGENTS_MAP_RELAY'],file=f)
time.sleep(30)
""")
        stub.chmod(0o700)
        stop = threading.Event()
        def cancel():
            for _ in range(100):
                if marker.exists() and marker.stat().st_size:
                    break
                time.sleep(.02)
            stop.set()
        watcher = threading.Thread(target=cancel)
        watcher.start()
        with mock.patch.object(service, 'executable', return_value=str(stub)), self.assertRaises(RuntimeError):
            service.request("models.benchmark", {}, stop)
        watcher.join()
        pid, relay = marker.read_text().split()
        self.assertFalse(Path(relay).exists())
        status = Path('/proc') / pid / 'stat'
        for _ in range(40):
            try:
                if status.read_text().split()[2] == 'Z':
                    return
            except FileNotFoundError:
                return
            time.sleep(.025)
        self.fail('Benchmark child survived cancellation')

    def test_lower_context_and_batch_withheld(self):
        old = "[Qwen]\nctx-size = 98304\nubatch-size = 1024\n"
        for ctx, batch in ((90112, 512), (98304, 512), (90112, 1024)):
            with self.assertRaises(ValueError):
                llama_tune.tuned_ini(old, dict(name="Qwen", ctx=ctx, ubatch=batch, batch=2048))

    def test_retry_combined_run_with_small_batch(self):
        import json
        attempts = []
        def run(argv, timeout, cancel):
            attempts.append(argv[argv.index("-ub")+1])
            return json.dumps([{"n_ubatch": 512, "avg_ts": 100, "n_prompt": 1}]), len(attempts) != 1
        with mock.patch.object(llama_tune, "bench_binary", return_value="/unused"), \
                mock.patch("context_ctl.read_gguf", return_value={}), mock.patch("context_ctl.kv_layout", return_value=(65536, 1)):
            row = llama_tune.measure("test", "fixture", run=run,
                                      totals=lambda: ((4 if len(attempts) < 3 else 8) * 2**30, 24 * 2**30, 0))
        self.assertEqual(attempts, ["512,1024,2048", "512", "512"])
        self.assertEqual(row["ubatch"], 512)

    def test_pacman_preview_requires_local_package(self):
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from install_dialog import reviewed_step
        from harnesses import Way
        ways = [Way("package", packages=(("pacman", "fixture"),))]
        with mock.patch("shutil.which", return_value="/usr/bin/pacman"), \
                mock.patch("ai_core.read_bounded_output", side_effect=[(b"fixture", True), (b"", False)]) as query:
            self.assertEqual(reviewed_step("agent", "pi", ways, "install", "").kind, "package")
            self.assertIsNone(reviewed_step("agent", "pi", ways, "install", "").run)
            self.assertEqual(query.call_args.args[0], ["/usr/bin/pacman", "-Si", "--", "fixture"])
