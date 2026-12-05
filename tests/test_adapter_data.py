import dataclasses
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import adapter_data  # noqa: E402
import agent_security  # noqa: E402
import harnesses  # noqa: E402

CALLABLES = {"sessions", "access", "security", "latest", "installer", "detect", "usage", "limits", "local_llm",
             "skills", "mcp", "details", "models"}       # skills and mcp hold functions (listed, write): compared by what they do
# Settings files with values set, so the security readers have something to read.
FIXTURES = {
    ".claude/settings.json": json.dumps({"permissions": {"defaultMode": "acceptEdits", "allow": ["Bash(git status)"],
                                                         "deny": ["Read(.env)"]},
                                         "sandbox": {"enabled": True}}),
    # Copilot: the lists only in its managed file (the fallback).
    ".copilot/settings.json": json.dumps({"defaultPermissionMode": "assisted"}),
    ".copilot/config.json": json.dumps({"trustedFolders": ["/home/u/work"], "allowedUrls": ["github.com"]}),
    ".codex/config.toml": 'approval_policy = "never"\n[sandbox_workspace_write]\nnetwork_access = true\n'
                          '[projects."/home/u/a"]\ntrust_level = "trusted"\n[projects."/home/u/b"]\n'
                          'trust_level = "untrusted"\n',
    ".config/cursor/cli-config.json": json.dumps({"approvalMode": "unrestricted", "sandbox": {"mode": "enabled"},
                                                  "permissions": {"allow": ["ls"]}}),
    # Folder lists of the skills readers.
    ".omp/agent/settings.json": json.dumps({"skills": ["~/x/skills"]}),
    ".config/crush/crush.json": json.dumps({"options": {"skills_paths": ["~/y/skills"]}}),
    ".grok/config.toml": '[skills]\npaths = ["~/z/skills"]\n',
    ".hermes/config.yaml": "approvals:\n  mode: off\nsecurity:\n  redact_secrets: false\nterminal:\n  backend: docker\n"
                           "skills:\n  external_dirs:\n    - ~/h/skills\n",
    ".pi/agent/settings.json": json.dumps({"defaultTools": ["read", "grep", "find", "ls"], "skills": ["~/p/skills"]}),
    ".openclaw/openclaw.json": json.dumps({"skills": {"load": {"extraDirs": ["~/o/skills"]}}}),
    ".config/opencode/opencode.json": json.dumps({"permission": {"edit": "ask", "bash": {"*": "allow"},
                                                                 "webfetch": {"git *": "allow", "*": "ask"}}}),
}
MCP_SAMPLE = json.dumps({"mcp_servers": {"old": {"command": "a"}}})


SNAPSHOTS = ROOT / "tests/adapter_snapshots"


def snapshot(harness, home: Path) -> dict:
    """Everything an adapter yields in the fixture home, as plain JSON (paths relative to that home):
    its facts, sign-in, security report, folder lists and MCP edits. A TOML file is checked against
    the snapshot of what it yielded when it was approved (made from the Python adapter it replaced).
    After an intended change: python3 tests/test_adapter_data.py --update-snapshots"""
    def plain(value):
        text = json.dumps(value, default=lambda o: dataclasses.asdict(o) if dataclasses.is_dataclass(o) else str(o),
                          ensure_ascii=False)
        return json.loads(text.replace(str(home), "~"))
    out = {f.name: plain(getattr(harness, f.name)) for f in dataclasses.fields(harnesses.Harness)
           if f.name not in CALLABLES}
    if not harness.plan_limits:
        out.pop("plan_limits")         # only an adapter that has it (the snapshots before it stay as they were)
    if not harness.project:
        out.pop("project")             # the same for the AI Project Center's [project] table
    if not harness.refused:
        out.pop("refused")             # only an add-on signed before 2.3.5 has refused tables
    if not harness.ask:
        out.pop("ask_stdin")           # how its ask reads the prompt: only an adapter with an ask
    if not harness.advise_pin:
        out.pop("advise_pin")          # 2.3.8: only an adapter whose local helper run is pinned to its folder
        out.pop("details_dir")         # (the folder it is pinned to; the others' readers show it in "details")
    out["access"] = plain(harness.access()) if harness.access else None
    if harness.security:
        report = agent_security.Report(harness.command, True)
        harness.security(report)
        out["security"] = plain({"settings": report.settings, "rules": report.rules, "files": report.files,
                                 "note": report.note})
    else:
        out["security"] = None
    def attempt(function, *args):
        try:
            return plain(function(*args))
        except Exception as error:                 # an error is a result too (same error, same text)
            return f"error: {type(error).__name__}: {error}"
    def reader(function) -> str:
        """A reader the app has by its name; the adapter's own (module or hook) as "own"."""
        module = getattr(function, "__module__", "") or ""
        return "own" if module.startswith(("harness_", "adapter_hooks_")) else name_of(function)
    out["sessions"] = {"collect": reader(harness.sessions.collect), "note": harness.sessions.note()} \
        if harness.sessions else None
    out["usage"] = name_of(harness.usage) if harness.usage else None
    out["latest"] = name_of(harness.latest) if harness.latest else None
    out["installer"] = type(harness.installer()).__name__ if harness.installer else None
    for field in ("detect", "limits", "details"):
        out[field] = getattr(harness, field) is not None
    out["models"] = [name_of(f) for f in harness.models] if harness.models else None
    llm = harness.local_llm
    if llm is None:
        out["local_llm"] = None
    else:
        texts = [""] * len(llm.files)
        added = llm.transform(texts, "llamacpp", "llama.cpp", "http://127.0.0.1:8080/v1", ["m1", "m2"],
                              {"m1": 8192}, "m1", True, False)
        out["local_llm"] = {"files": list(llm.files), "added": plain(added),
                            "connected": llm.connected(added, "llamacpp"), "active": llm.active(added, "llamacpp"),
                            "removed": attempt(llm.transform, added, "llamacpp", "llama.cpp",
                                               "http://127.0.0.1:8080/v1", ["m1", "m2"], {"m1": 8192}, "m1",
                                               True, True)}
    sk = harness.skills
    out["skills"] = None if sk is None else {
        "dirs": list(sk.dirs), "own": sk.own, "settings_list": sk.settings_list, "settings_file": sk.settings_file,
        "listed": attempt(sk.listed) if sk.listed else None,
        "write": [attempt(sk.write, "", "/home/u/skills", False),
                  attempt(sk.write, "skills:\n  external_dirs:\n    - /home/u/skills\n", "/home/u/skills", True),
                  attempt(sk.write, '{"skills": ["/home/u/skills"]}', "/home/u/skills", True)] if sk.write else None}
    m = harness.mcp
    sample = "" if m is not None and m.format == "yaml" else MCP_SAMPLE
    out["mcp"] = None if m is None else {
        "path": m.path, "format": m.format, "key": m.key, "shape": m.shape, "in_app": m.in_app,
        "write": [attempt(m.write, sample, "new", item) for item in ({"command": "b"}, None)] if m.write else None,
        "read": attempt(m.read, sample) if m.read else None,
        "native": attempt(m.native, {"command": "x", "args": ["a"], "env": {"K": "v"}}) if m.native else None}
    return out


def python_adapter(command: str):
    import importlib
    return importlib.import_module(f"harness_{command.replace('-', '_')}").HARNESS


def name_of(function) -> str:
    return getattr(function, "__qualname__", "") if "." in getattr(function, "__qualname__", "") else \
        f"{function.__module__}.{function.__name__}"


class SameAsApprovedTest(unittest.TestCase):
    """Each adapter file yields what its snapshot holds: first the Python adapter it replaced (the
    files were proven equal to those before they went), then each intended change, approved by
    updating the snapshot."""
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        for rel, text in FIXTURES.items():
            path = Path(self.home.name) / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        import skills_ctl
        for module in (agent_security, skills_ctl):
            patch = mock.patch.object(module, "HOME", Path(self.home.name))
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.home.cleanup)

    def security_of(self, harness):
        report = agent_security.Report(harness.command, True)
        harness.security(report)
        return report.settings, report.rules, report.files

    def test_every_adapter_file_matches_its_snapshot(self):
        for path in sorted(adapter_data.ADAPTERS.glob("*.toml")):
            with self.subTest(file=path.name):
                stored = SNAPSHOTS / f"{path.stem}.json"
                self.assertTrue(stored.is_file(), f"no snapshot for {path.name}")
                self.assertEqual(snapshot(adapter_data.load(path), Path(self.home.name)),
                                 json.loads(stored.read_text()))

    def test_the_new_facts_are_really_used(self):
        load = lambda c: adapter_data.load(adapter_data.ADAPTERS / f"{c}.toml")
        self.assertEqual(load("grok").skills.listed(), ["~/z/skills"])
        self.assertEqual(load("crush").skills.listed(), ["~/y/skills"])
        _settings, rules, _files = self.security_of(load("codex"))
        self.assertEqual(rules[0][2], ["/home/u/a"])                       # only the trusted project
        _settings, rules, _files = self.security_of(load("copilot"))
        self.assertEqual([r[2] for r in rules], [["/home/u/work"], ["github.com"]])   # from the managed file
        self.assertIn('"schema_version": 1', load("muse").mcp.write("{}", "x", {"command": "c"}))

    def test_the_fixture_is_really_read(self):
        settings, rules, _files = self.security_of(adapter_data.load(adapter_data.ADAPTERS / "claude.toml"))
        self.assertEqual(settings[0].current, "acceptEdits")
        self.assertEqual([title for title, _key, _entries in rules], ["Allowed without asking", "Never allowed"])


class CheckTest(unittest.TestCase):
    """A file that cannot be used is refused, naming the place."""

    def claude(self) -> dict:
        return tomllib.loads((adapter_data.ADAPTERS / "claude.toml").read_text())

    def refused(self, data, words):
        with self.assertRaises(adapter_data.AdapterError) as caught:
            adapter_data.harness(data, "test.toml")
        self.assertIn(words, str(caught.exception))

    def test_unknown_key(self):
        data = self.claude()
        data["homepgae"] = "x"                                    # a typo
        self.refused(data, "unknown key “homepgae”")

    def test_wrong_type(self):
        data = self.claude()
        data["data"] = "~/.claude"
        self.refused(data, "data: must be a list of texts")

    def test_missing_command(self):
        data = self.claude()
        del data["command"]
        self.refused(data, "“command” is missing")

    def test_reader_the_app_does_not_have(self):
        data = self.claude()
        data["sessions"]["reader"] = "my-own"
        self.refused(data, "is not one the app has")

    def test_choice_needs_a_value_or_unset(self):
        data = self.claude()
        del data["security"]["settings"][0]["choices"][0]["value"]
        self.refused(data, "needs either “value” or “unset = true”")

    def test_risk_range(self):
        data = self.claude()
        data["security"]["settings"][0]["choices"][0]["risk"] = 7
        self.refused(data, "0 (safe) to 3 (high)")

    def test_project_env_takes_plan_run_setup_tables_of_safe_variables(self):
        """[project.env] (Maprisma's adapters_test): only audited names, each with its own values."""
        def with_env(env) -> dict:
            data = self.claude()
            data["project"]["env"] = env
            return data
        harness = adapter_data.harness(with_env({"plan": {"GOOSE_MODE": "auto"}, "run": {"GOOSE_MODE": "auto"}}),
                                       "test.toml")
        self.assertEqual(json.loads(harness.project)["env"]["run"], {"GOOSE_MODE": "auto"})
        for bad in ({"review": {"A": "b"}}, {"plan": "A=b"}, {"plan": {"LD_PRELOAD": "/x.so"}},
                    {"plan": {"XDG_CONFIG_HOME": "/x"}}, {"plan": {"HOME": "/x"}}, {"plan": {"lower": "x"}},
                    {"plan": {"A": 1}}, {"plan": {"GOOSE_MODE": "yolo"}}, "GOOSE_MODE=auto"):
            with self.subTest(env=bad):
                self.refused(with_env(bad), "project.env")

    def test_copilot_project_env_turns_off_what_the_user_could_switch_on(self):
        data = tomllib.loads((adapter_data.ADAPTERS / "copilot.toml").read_text())
        off = {"COPILOT_ALLOW_ALL": "false", "COPILOT_ASSISTED_APPROVAL": "false",
               "GITHUB_COPILOT_PROMPT_MODE_EXTENSIONS": "false", "GITHUB_COPILOT_PROMPT_MODE_REPO_HOOKS": "false",
               "GITHUB_COPILOT_PROMPT_MODE_WORKSPACE_MCP": "false", "COPILOT_AUTO_UPDATE": "false"}
        self.assertEqual(data["project"]["env"], {"plan": off, "run": off})
        with self.assertRaises(adapter_data.AdapterError):
            adapter_data.check_project_env({"plan": {"COPILOT_ALLOW_ALL": "true"}}, "x")
        for name in ("COPILOT_AUTO_UPDATE", "GITHUB_COPILOT_PROMPT_MODE_REPO_HOOKS", "GITHUB_COPILOT_PROMPT_MODE_WORKSPACE_MCP"):
            with self.subTest(name=name), self.assertRaises(adapter_data.AdapterError):
                adapter_data.check_project_env({"plan": {name: "true"}}, "x")
        import ai_core
        self.assertTrue(ai_core.is_agent_session_var("CLAUDE_RELAUNCH_SESSION_ADD_DIRS"))
        self.assertTrue(ai_core.is_agent_session_var("CLAUDE_BG_SESSION_PERMISSION_RULES"))

    def test_goose_project_env_has_tools_only_where_it_works(self):
        data = tomllib.loads((adapter_data.ADAPTERS / "goose.toml").read_text())
        # Planning and execution keep the user's own goose mode; only setup is forced to "chat" (no tools).
        self.assertEqual(data["project"]["env"], {"setup": {"GOOSE_MODE": "chat"}})
        self.assertEqual(data["project"]["access_modes"], ["read-only"])

    def test_project_commands_capabilities_and_denied_marker(self):
        """Task 104: run_commands / run_commands_push, capabilities per level and the denied marker."""
        def project(**changes) -> dict:
            data = self.claude()
            data["project"].update(changes)
            for key in [k for k, v in changes.items() if v is None]:
                del data["project"][key]
            return data
        harness = adapter_data.harness(self.claude(), "test.toml")
        facts = json.loads(harness.project)
        self.assertIn("Bash(git commit:*)", facts["run_commands"])
        self.assertNotIn("Bash(git push:*)", facts["run_commands"])
        self.assertIn("Bash(git push:*)", facts["run_commands_push"])
        # run_commands_push needs run_commands; Edit + commands needs run_commands.
        self.refused(project(run_commands=None), "run_commands_push needs project.run_commands")
        self.refused(project(run_commands=None, run_commands_push=None,
                             access_modes=["read-only", "project-edit", "project-commands"]),
                     "project-commands needs project.run_commands")
        self.refused(project(access_modes=["read-only", "everything"]), "project.access_modes")
        # Their argv like the others: the agent's own command, the prompt never in argv (2.3.5: on stdin
        # here; a table that would carry it is left out, see test_prompt_argv).
        self.refused(project(run_commands=["sh", "-c"]), "project.run_commands must start")
        self.refused(project(run_commands_push=["claude", "--", "x"]), "project.run_commands_push must start")
        with self.assertRaises(adapter_data.AdapterError):
            adapter_data.check(project(run_commands_push=["claude", "x{prompt}"]), "test.toml")
        for bad in ({"everything": {"edit": True}}, {"project-edit": {"sudo": True}},
                    {"project-edit": {"edit": "yes"}}, {"project-edit": True}):
            with self.subTest(capabilities=bad):
                self.refused(project(capabilities=bad), "project.capabilities")
        self.refused(project(denied_marker="  "), "empty project.denied_marker")
        self.refused(project(denied_marker=3), "project.denied_marker")
        env = adapter_data.harness(project(env={"run_commands": {"GOOSE_MODE": "auto"},
                                                "run_commands_push": {"GOOSE_MODE": "auto"}}), "test.toml")
        self.assertEqual(set(json.loads(env.project)["env"]), {"run_commands", "run_commands_push"})
        self.refused(project(env={"run_commands": {"LD_PRELOAD": "/x.so"}}), "project.env")

    def test_the_agents_declare_what_each_level_can_do(self):
        def project(name):
            return tomllib.loads((adapter_data.ADAPTERS / f"{name}.toml").read_text())["project"]
        claude, codex, agy = project("claude"), project("codex"), project("agy")
        # Claude and agy: a fixed list of commands, no network; push only in the push variant.
        for facts in (claude, agy):
            self.assertEqual(facts["capabilities"]["project-commands"],
                             {"edit": True, "shell": True, "outside_project": True, "git_commit": True})
            self.assertTrue(facts["capabilities"]["project-commands-push"]["git_push"])
            self.assertNotIn("network", facts["capabilities"]["project-commands-push"])
        # No bare make, npm exec, dart run or cmake: they run any command line (review rounds 1-2).
        words = " ".join(claude["run_commands"] + agy["run_commands"])
        for word in ("Bash(make:*)", "Bash(make build:*)", "npm exec", "pnpm exec", "dart run", "cmake",
                     "command(make)", "command(make ", "git push"):
            self.assertNotIn(word, words)
        self.assertIn("Bash(make build)", claude["run_commands"])
        # Codex: Edit files can't commit, no install outside the project, network only with Allow push.
        self.assertEqual(codex["capabilities"]["project-edit"], {"edit": True, "shell": True})
        self.assertNotIn("outside_project", codex["capabilities"]["project-commands"])
        self.assertIn("sandbox_workspace_write.network_access=false", codex["run_commands"])
        self.assertIn("sandbox_workspace_write.network_access=true", codex["run_commands_push"])
        self.assertNotIn("~/.local", " ".join(codex["run_commands_push"]))
        # agy: plan and run override the user's allow list; it stops at a denied command.
        self.assertIn('"permissions":{"allow":[]}', agy["plan"][agy["plan"].index("--settings") + 1])
        self.assertIn('"permissions":{"allow":[]}', agy["run"][agy["run"].index("--settings") + 1])
        self.assertEqual(agy["denied_marker"], "jetski: no output produced")
        # Copilot: Edit project files only; Goose and Pi stay read-only.
        copilot = project("copilot")
        self.assertNotIn("run_commands", copilot)
        self.assertEqual(copilot["capabilities"], {"project-edit": {"edit": True}})
        for name in ("goose", "pi"):
            self.assertEqual(project(name)["access_modes"], ["read-only"])
            self.assertNotIn("run_commands", project(name))

    def test_every_adapter_file_loads(self):
        for path in sorted(adapter_data.ADAPTERS.glob("*.toml")):
            with self.subTest(file=path.name):
                self.assertEqual(adapter_data.load(path).command, path.stem)


def update_snapshots(source: str = "toml"):
    """Write the snapshots: of the TOML files (after an intended change), or with "python" of the
    Python adapters still there (the reference a converted file must match)."""
    case = SameAsApprovedTest()
    case.setUp()
    try:
        SNAPSHOTS.mkdir(exist_ok=True)
        for path in sorted(adapter_data.ADAPTERS.glob("*.toml")):
            if source == "python" and not (ROOT / f"harness_{path.stem.replace('-', '_')}.py").is_file():
                continue                   # converted earlier: its snapshot stays
            harness = python_adapter(path.stem) if source == "python" else adapter_data.load(path)
            data = snapshot(harness, Path(case.home.name))
            (SNAPSHOTS / f"{path.stem}.json").write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
            print(f"{path.stem}.json")
    finally:
        case.doCleanups()


if __name__ == "__main__":
    if "--update-snapshots" in sys.argv:
        update_snapshots("python" if "--from-python" in sys.argv else "toml")
    else:
        unittest.main()
