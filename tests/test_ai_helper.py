import json
import sys
import tempfile
import os
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import isolate  # noqa: E402
import agent_profiles  # noqa: E402
import ai_helper  # noqa: E402
import plugin_ai  # noqa: E402


class AiHelperTest(unittest.TestCase):
    """The app's side of plugin_ai (its own tests are in ~/Projects/omarchy-plugin-ai): which agent,
    from the app's adapters and Settings, and its runs in the shared log under the app's name."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        isolate.desktop_in(self, self.home)
        patcher = mock.patch.object(agent_profiles, "WORK_DIR", self.home / "work")
        patcher.start()
        self.addCleanup(patcher.stop)
        which = mock.patch("shutil.which", lambda name: f"/usr/bin/{name}")
        which.start()
        self.addCleanup(which.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_chosen_agent_from_settings_else_the_first(self):
        with mock.patch("ai_core.setting", lambda key: "codex" if key == "ai_checks_agent" else None):
            self.assertEqual(ai_helper.chosen({"claude", "codex"}), "codex")
            self.assertEqual(ai_helper.in_order({"claude", "codex"}), ["codex", "claude"])
            self.assertEqual(ai_helper.chosen({"claude"}), "claude")
        self.assertIsNone(ai_helper.chosen(set()))

    def test_look_up_goes_into_the_shared_log_under_the_apps_name(self):
        def run(argv, **_kw):
            return json.dumps({"type": "result", "result": "ok", "usage": {"input_tokens": 10,
                                                                           "output_tokens": 5}}).encode(), True
        self.assertEqual(ai_helper.look_up("claude", "mcp-updates", "PROMPT", {}, run=run,
                                           result_of=lambda a: "2 updates found"), "ok")
        last = plugin_ai.runs()[-1]
        self.assertTrue(str(plugin_ai.log_file()).startswith(str(self.home)))
        self.assertEqual((last["plugin"], last["task"], last["result"]), (ai_helper.plugin_id(), "mcp-updates",
                                                                          "2 updates found"))
        self.assertEqual(ai_helper.totals("claude").tokens, 15)

    def test_who_pays(self):
        import types
        access = {"claude": types.SimpleNamespace(env=("ANTHROPIC_API_KEY",))}
        with mock.patch("agent_status.access_table", lambda: access), \
                mock.patch("agent_details.details_for", lambda c: types.SimpleNamespace(plan="Max 5x" if c == "claude" else "")):
            self.assertEqual(ai_helper.billing("claude", {}), ("plan", "Max 5x"))
            self.assertEqual(ai_helper.billing("claude", {"ANTHROPIC_API_KEY": "sk-x"}), ("key", ""))   # the key wins
            self.assertEqual(ai_helper.billing("codex", {}), ("unknown", ""))

    def test_task_argv_points_to_the_task_file_not_the_prompt(self):
        argv = ai_helper.task_argv("claude", "do; rm -rf x")
        self.assertEqual((argv[0], argv[1:4], argv[-1]),
                         ("/usr/bin/claude", ["--permission-mode", "manual", "--strict-mcp-config"],
                          ai_helper.task_instruction("do; rm -rf x")))
        # Other accounts can read command lines: the task itself is not on it.
        self.assertFalse(any("rm -rf" in a for a in argv))
        self.assertIsNone(ai_helper.task_argv("pi", "x"))         # no task fact

    def test_the_task_file_is_private(self):
        import stat
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CACHE_HOME": tmp}):
            ai_helper.write_task_prompt("secret task")
            path = ai_helper.task_prompt_path("secret task")
            self.assertTrue(str(path).startswith(tmp + "/ai-agents-map/tasks/"))
            self.assertEqual(path.read_text(), "secret task")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            self.assertIn(str(path), ai_helper.task_instruction("secret task"))


class SharedLibraryTest(unittest.TestCase):
    """plugin_ai is vendored whole (API 2); the plugin reads the shared log and calls API 1 only."""

    ROOT = Path(__file__).resolve().parent.parent

    def test_an_api_2_log_reads_as_before(self):
        import datetime as dt
        import smart_check
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "runs.json"
            now = dt.datetime(2026, 12, 4, 12, 0)
            log.write_text(json.dumps({"api": 2, "runs": [
                {"when": "2026-12-04T10:00:00", "plugin": "chords", "task": "song-lookup", "agent": "pi",
                 "kind": "ask", "ok": True, "input": 100, "cached": 0, "output": 20, "cost": 0.5},
                {"when": "2026-12-04T09:00:00+00:00", "plugin": "ai-agents-map", "task": "smart-check",
                 "agent": "claude", "kind": "look-up", "ok": True, "input": 10, "cached": 5, "output": 5,
                 "cost": float("nan")},
                "not a run"]}))
            os.chmod(log, 0o600)
            found = plugin_ai.runs(log)
            self.assertEqual(len(found), 2)
            totals = plugin_ai.totals(found, now=now)
            self.assertEqual((totals.runs, totals.tokens, totals.cost), (2, 140, 0.5))   # NaN cost dropped
            self.assertEqual(dict(plugin_ai.per_day(found, days=1, now=now))[now.date()], 140)
            self.assertEqual({(c.plugin, c.task) for c in smart_check.categories(found, now=now)},
                             {("chords", "song-lookup"), ("ai-agents-map", "smart-check")})

    def test_the_plugin_calls_only_api_1(self):
        import ast
        source = (self.ROOT / "plugin_ai.py").read_text(encoding="utf-8")
        split = next(i for i, line in enumerate(source.splitlines(), 1) if line.startswith("# === API 2"))
        api_2 = set()
        for node in ast.parse(source).body:
            if node.lineno > split:
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                    api_2.add(node.name)
                elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    api_2 |= {t.id for t in targets if isinstance(t, ast.Name)}
        self.assertIn("ask", api_2)
        for path in sorted(self.ROOT.glob("**/*.py")):
            if path.name == "plugin_ai.py" or "__pycache__" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
                    and isinstance(n.value, ast.Name) and n.value.id == "plugin_ai"}
            used |= {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "plugin_ai"
                     for a in n.names}
            with self.subTest(module=str(path.relative_to(self.ROOT))):
                self.assertEqual(sorted(used & api_2), [])


if __name__ == "__main__":
    unittest.main()
