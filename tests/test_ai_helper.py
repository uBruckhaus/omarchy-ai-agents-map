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
    """plugin_ai is vendored whole (API 5); the plugin reads the shared log and calls API 1 only (with
    API 4's private prompt files, defined beside API 1: no prompt in argv), and of the later APIs only the
    loopback client the local helper asks its model server with (2.4.0: local_http, which checks the
    accepting socket's owner with check_peer before the first byte; never ask(), helpers() or an agent)."""

    LOOPBACK_CLIENT = {"local_http", "AskError", "LOCAL_HOST", "LOCAL_PORTS", "port_is_trusted", "check_peer",
                       "accepting_owners", "local_server_model_loadable"}

    ROOT = Path(__file__).resolve().parent.parent

    def test_an_api_3_log_reads_as_before(self):
        import datetime as dt
        import smart_check
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "runs.json"
            now = dt.datetime(2026, 12, 4, 12, 0)
            log.write_text(json.dumps({"api": 3, "runs": [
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

    @staticmethod
    def library_uses(tree) -> tuple[set, list]:
        """(names of plugin_ai a module uses, ways of reaching it that hide the name). Tracks every
        `import plugin_ai [as x]`; `from plugin_ai import *`, the module object used other than as
        `x.name` (getattr/vars/hasattr, passed on, assigned, x.__dict__), and "plugin_ai" as a call's
        argument or a subscript (import_module, __import__, sys.modules) are refused: they could
        reach any name."""
        import ast
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        aliases, used, hidden = set(), set(), []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "plugin_ai":
                        aliases.add(alias.asname or "plugin_ai")
            elif isinstance(node, ast.ImportFrom) and node.module == "plugin_ai":
                for alias in node.names:
                    if alias.name == "*":
                        hidden.append(f"line {node.lineno}: from plugin_ai import *")
                    used.add(alias.name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in aliases and not isinstance(node.ctx, ast.Store):
                parent = parents.get(node)
                if isinstance(parent, ast.Attribute) and parent.value is node and not parent.attr.startswith("__"):
                    used.add(parent.attr)
                else:
                    hidden.append(f"line {node.lineno}: {node.id} used as a module object")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                parent = parents.get(node)
                if node.value == "plugin_ai" and (isinstance(parent, (ast.Call, ast.Subscript, ast.keyword))):
                    hidden.append(f"line {node.lineno}: 'plugin_ai' named in a string")   # import_module, sys.modules
                elif node.value.startswith("plugin_ai."):            # mock.patch("plugin_ai.look_up_argv")
                    used.add(node.value.split(".")[1])
        return used, hidden

    def test_the_plugin_calls_only_api_1(self):
        import ast
        source = (self.ROOT / "plugin_ai.py").read_text(encoding="utf-8")
        split = next(i for i, line in enumerate(source.splitlines(), 1) if line.startswith("# === API 2"))
        later = set()        # API 2 and API 3: everything below the API 2 line
        for node in ast.parse(source).body:
            if node.lineno > split:
                if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                    later.add(node.name)
                elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    later |= {t.id for t in targets if isinstance(t, ast.Name)}
        self.assertTrue({"ask", "helpers", "release_local", "destination", "forwarding_warning"} <= later)
        self.assertTrue(self.LOOPBACK_CLIENT <= later)
        self.assertFalse({"ask", "helpers", "release_local"} & self.LOOPBACK_CLIENT)
        for path in sorted(self.ROOT.glob("**/*.py")):
            if path.name == "plugin_ai.py" or "__pycache__" in path.parts:
                continue
            used, hidden = self.library_uses(ast.parse(path.read_text(encoding="utf-8")))
            with self.subTest(module=str(path.relative_to(self.ROOT))):
                self.assertEqual(hidden, [])
                self.assertEqual(sorted((used & later) - self.LOOPBACK_CLIENT), [])

    def test_the_guard_sees_hidden_uses(self):
        import ast
        for code in ("import plugin_ai as p\np.ask('x', 'q')", "from plugin_ai import *",
                     "import plugin_ai\ngetattr(plugin_ai, 'ask')", "import plugin_ai\nx = plugin_ai",
                     "import importlib\nimportlib.import_module('plugin_ai')",
                     "import sys\nsys.modules['plugin_ai'].ask", "__import__('plugin_ai').ask", "from plugin_ai import ask as a",
                     "import plugin_ai\nplugin_ai.__dict__['ask']"):
            with self.subTest(code=code):
                used, hidden = self.library_uses(ast.parse(code))
                self.assertTrue(hidden or "ask" in used)

    def test_forwarding_warning_names_helper_and_cannot_check(self):
        warning = ai_helper.forwarding_warning("Pi · llama.cpp at 127.0.0.1:8080 · gemma")
        self.assertIn("Pi · llama.cpp at 127.0.0.1:8080 · gemma", warning)
        self.assertIn("cannot check this", warning)

    def test_bionic_access_text_has_no_locality_promise(self):
        import adapter_data
        import agent_status
        how = agent_status.access_table()["bionic"].how
        self.assertNotIn("on this computer", how.lower())
        # Even the legacy signed add-on string is normalized at runtime.
        normalized = adapter_data._access({"how": "Nothing: it runs models on this computer"})()
        self.assertNotIn("on this computer", normalized.how.lower())

    def test_projects_setup_destination_names_inherited_runtime_address(self):
        import types
        import agent_details as ad
        import projects_controller
        ctrl = projects_controller.ProjectsController(lambda *a: {}, lambda *a: None, lambda *a: None)
        ctrl.profiles = [{"id": "pi", "name": "Pi", "setup_argv": ["pi", "-p"]},
                         {"id": "claude", "name": "Claude Code", "setup_argv": ["claude", "-p"]}]
        ctrl.runtimes = [{"key": "llamacpp", "name": "llama.cpp",
                          "bindings": {"pi": {"provider": "llama-local", "models": ["gemma"]}}}]
        ctrl.setup_agent = "pi"
        host_rt = types.SimpleNamespace(key="llamacpp", name="llama.cpp", address="127.0.0.1:8080")
        project = {"team": [{"agent": "pi", "role": "lead", "runtime": "llamacpp",
                             "provider": "llama-local", "model": "gemma"}]}
        empty_details = lambda _a: ad.Details()
        self.assertEqual(ctrl.setup_destination(project, [host_rt], details_for=empty_details),
                         "Pi · llama.cpp at 127.0.0.1:8080 · gemma")
        # Also resolves runtime address when only provider is set on the team member.
        project_provider = {"team": [{"agent": "pi", "role": "lead", "provider": "llama-local", "model": "gemma"}]}
        self.assertEqual(ctrl.setup_destination(project_provider, [host_rt], details_for=empty_details),
                         "Pi · llama.cpp at 127.0.0.1:8080 · gemma")
        # When the agent's provider config points to another endpoint (e.g. 9090 or remote), show that endpoint.
        moved_9090 = lambda _a: ad.Details(providers=[ad.provider_for_url("llama-local", "http://127.0.0.1:9090/v1")])
        self.assertEqual(ctrl.setup_destination(project, [host_rt], details_for=moved_9090),
                         "Pi · llama.cpp at 127.0.0.1:9090 · gemma")
        moved_remote = lambda _a: ad.Details(providers=[ad.provider_for_url("llama-local", "https://remote.example/v1")])
        self.assertEqual(ctrl.setup_destination(project, [host_rt], details_for=moved_remote),
                         "Pi · llama-local at https://remote.example:443 · gemma")
        ctrl.setup_agent = "claude"
        self.assertEqual(ctrl.setup_destination(project, [host_rt], details_for=empty_details), "Claude Code")

if __name__ == "__main__":
    unittest.main()
