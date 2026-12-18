"""Agents come from their adapters only: the core asks an agent's facts (home, activity, details,
security settings, research, rewrite, …) and never names one. A new agent is an adapter (or an
add-on), nothing in the core changes."""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import harnesses  # noqa: E402
from test_llm_engine import string_constants  # noqa: E402

# The libraries adapters pick from by name (readers, installers, MCP entry shapes, usage readers,
# host names), and the registry itself: these may name agents.
LIBRARIES = {"adapter_data.py", "agent_status.py", "install_ctl.py", "mcp_ctl.py", "traffic.py", "plugin_costs.py",
             "harnesses.py", "i18n.py", "edition.py",
             "plugin_ai.py"}     # vendored for every plugin: its defaults; the app passes its adapters' facts


class NoAgentNamesTest(unittest.TestCase):
    def test_the_core_names_no_agent(self):
        agents = harnesses.built_in_adapters()
        names = {h.command for h in agents} | {h.name for h in agents}
        for path in sorted(ROOT.glob("*.py")):
            if path.name in LIBRARIES or path.name.startswith("provider_"):
                continue
            with self.subTest(module=path.name):
                self.assertEqual(sorted(string_constants(path) & names), [])


class FactsTest(unittest.TestCase):
    """The adapters' facts say what the core's name tables said before."""

    def facts(self, name) -> dict:
        return {h.command: getattr(h, name) for h in harnesses.built_in_adapters() if getattr(h, name)}

    def test_same_as_the_old_tables(self):
        self.assertEqual(set(self.facts("web_search")), {"claude", "codex", "gemini", "grok", "copilot",
                                                         "cursor-agent", "agy"})
        self.assertEqual(set(self.facts("chat_app")), {"bionic"})
        self.assertEqual(self.facts("herdr"), {"cursor-agent": "cursor"})
        self.assertEqual(self.facts("program_dir"), {"hermes": "~/.hermes/hermes-agent"})
        self.assertEqual(self.facts("logout"), {"claude": ("claude", "auth", "logout"), "codex": ("codex", "logout")})
        self.assertEqual(set(self.facts("research")), {"claude", "codex"})
        self.assertEqual(set(self.facts("rewrite")), {"claude", "codex"})
        self.assertEqual(set(self.facts("models")), {"claude", "codex", "dsh", "hermes", "opencode", "pi"})
        self.assertEqual(self.facts("sandbox_setting"), {"claude": "sandbox.enabled", "codex": "sandbox_mode",
                                                         "cursor-agent": "sandbox.mode", "agy": "enableTerminalSandbox"})
        self.assertEqual(self.facts("asks_setting"), {
            "claude": "permissions.defaultMode", "codex": "approval_policy", "copilot": "defaultPermissionMode",
            "cursor-agent": "approvalMode", "hermes": "approvals.mode", "opencode": "permission.bash",
            "pi": "defaultTools", "agy": "toolPermission"})
        self.assertEqual(set(self.facts("details")), {"claude", "codex", "copilot", "cursor-agent", "opencode",
                                                      "pi", "omp", "hermes", "dsh", "bionic", "openclaw", "goose",
                                                      "agy", "gemini", "grok", "crush"})
        self.assertEqual(self.facts("home")["pi"], "~/.pi/agent")
        self.assertEqual(self.facts("tools_setting"), {"pi": ("~/.pi/agent/settings.json", "defaultTools"),
                                                       "omp": ("~/.omp/agent/settings.json", "defaultTools")})

    def test_commands_hold_the_placeholders(self):
        import agent_profiles
        import skill_update
        from unittest import mock
        with mock.patch("agent_guard.servers", lambda c, *_a: ["figcraft", "pdf-craft"]):
            argv = agent_profiles.research_command("codex", "PROMPT", Path("/s.json"))
        # Closed in first (no connectors, plugins, hooks, each MCP server off), then its own argv.
        self.assertEqual(argv[1:], ["--disable", "apps", "--disable", "plugins", "--disable", "hooks",
                                    "-c", "mcp_servers.figcraft.enabled=false",
                                    "-c", "mcp_servers.pdf-craft.enabled=false",
                                    "--search", "exec", "--sandbox", "read-only", "--skip-git-repo-check",
                                    "--json", "--output-schema", "/s.json", "-"])
        for agent in ("codex", "claude"):                 # the question on stdin, never in the process list
            self.assertNotIn("PROMPT", agent_profiles.research_command(agent, "PROMPT", Path("/s.json")))
            self.assertEqual(agent_profiles.research_input(agent, "PROMPT"), b"PROMPT")
        self.assertEqual(skill_update.writer_command("codex", Path("/a.md"))[-2:], ["/a.md", "-"])
        self.assertTrue(skill_update.answers_in_file("codex"))
        self.assertFalse(skill_update.answers_in_file("claude"))

    def test_an_add_on_signed_before_gets_the_newer_facts(self):
        import dataclasses
        claude = next(h for h in harnesses.built_in_adapters() if h.command == "claude")
        defaults = {f.name: f.default for f in dataclasses.fields(harnesses.Harness)}
        old = dataclasses.replace(claude, **{n: defaults[n] for n in harnesses.NEWER_FACTS})   # as signed before
        self.assertEqual(old.home, "")
        filled = harnesses._with_newer_facts(old)
        self.assertEqual((filled.home, filled.logout, filled.sandbox_setting),
                         ("~/.claude", ("claude", "auth", "logout"), "sandbox.enabled"))
        self.assertIs(harnesses._with_newer_facts(claude), claude)

    def test_the_bundled_agent_add_ons_bring_the_project_commands(self):
        """2.1.0: the signed agent add-ons predate [project]; switched on, they hid the built-in
        adapters, so every agent was "not available" on the Projects tab. The app's own adapter gives
        the project commands to an add-on that has none, and only to one that has none."""
        import shutil
        if not shutil.which("ssh-keygen"):
            self.skipTest("needs OpenSSH's ssh-keygen")
        import addon_api
        import addons
        import project_center
        hooks = addon_api.Hooks()
        own = {h.command: h for h in harnesses.built_in_adapters() if h.project}
        self.assertTrue({"claude", "codex", "pi", "agy"} <= set(own))
        try:
            loaded = addons.load_all({f"agent-{c}" for c in own}, hooks=hooks)
            self.assertTrue({a.id for a in loaded if a.state == "loaded"} >= {f"agent-{c}" for c in own})
            for command, mine in own.items():
                with self.subTest(agent=command):
                    self.assertEqual(harnesses.get(command).project, mine.project)
            supported = {p["id"] for p in project_center.default_agent_profiles()
                         if p.get("project_supported") is not False and p.get("installed") is not False}
            self.assertEqual(supported, supported & set(own))        # only agents with a [project] table
            # Task 104: the add-ons get the Edit + commands commands and capabilities with it.
            claude_facts = json.loads(harnesses.get("claude").project)
            self.assertIn("run_commands_push", claude_facts)
            self.assertTrue(claude_facts["capabilities"]["project-commands"]["git_commit"])
            self.assertEqual(json.loads(harnesses.get("agy").project)["denied_marker"],
                             "jetski: no output produced")
        finally:
            addons.load_all(set(), dirs=(), hooks=hooks)        # back to the built-in tables
        import dataclasses
        claude = own["claude"]
        theirs = dataclasses.replace(claude, project='{"plan": ["claude"], "stdin": true}')
        self.assertEqual(harnesses._with_newer_facts(theirs).project, theirs.project)   # an add-on's own stays
        leaking = dataclasses.replace(claude, project='{"plan": ["claude", "{prompt}"]}')
        self.assertEqual(harnesses._with_newer_facts(leaking).project, "")             # 2.3.5: left out
        for project in ('{"plan": ["claude", "-p={prompt}"]}', '{"plan": ["claude", "{prompt_file}"], "stdin": true}',
                        '{"plan": ["claude"]', "not json"):           # embedded, wrong form, unreadable
            with self.subTest(project=project):
                self.assertEqual(harnesses._with_newer_facts(dataclasses.replace(claude, project=project)).project, "")

    def test_the_bundled_agent_add_ons_get_omarchy_4_6_package_names(self):
        """2.3.2: the signed agent add-ons predate the package names of Omarchy 4.6; switched on, they
        hid the built-in adapters, so Claude Code, Codex, … stayed "system" without a version."""
        import shutil
        if not shutil.which("ssh-keygen"):
            self.skipTest("needs OpenSSH's ssh-keygen")
        import addon_api
        import addons
        hooks = addon_api.Hooks()
        packages = {"claude": "claude-code", "codex": "openai-codex", "agy": "antigravity-cli",
                    "copilot": "github-copilot-cli", "crush": "crush-bin", "cursor-agent": "cursor-cli",
                    "pi": "pi-coding-agent"}
        try:
            loaded = addons.load_all({f"agent-{c}" for c in packages}, hooks=hooks)
            self.assertTrue({a.id for a in loaded if a.state == "loaded"} >= {f"agent-{c}" for c in packages})
            for command, package in packages.items():
                with self.subTest(agent=command):
                    self.assertEqual(harnesses.get(command).package, package)
        finally:
            addons.load_all(set(), dirs=(), hooks=hooks)

    def test_an_older_text_look_up_gives_way_to_one_that_says_its_tokens(self):
        import dataclasses
        claude = next(h for h in harnesses.built_in_adapters() if h.command == "claude")
        text_only = tuple(a if a != "json" else "text" for a in claude.research)
        old = dataclasses.replace(claude, research=text_only, research_output="text", task=())
        filled = harnesses._with_newer_facts(old)
        self.assertEqual((filled.research, filled.research_output), (claude.research, "claude-json"))
        self.assertEqual(filled.task, ("claude", "{prompt_file_instruction}"))

    def test_an_add_on_look_up_with_the_prompt_in_argv_is_left_out(self):
        # 2.3.5 (Maprisma 2.2.4): no longer replaced by the app's own look-up; it fails closed.
        import dataclasses
        codex = next(h for h in harnesses.built_in_adapters() if h.command == "codex")
        old = dataclasses.replace(codex, research=tuple("{prompt}" if a == "-" else a for a in codex.research))
        self.assertEqual(harnesses._with_newer_facts(old).research, ())
        project = dataclasses.replace(codex, project=codex.project.replace('"-"', '"{prompt}"'))
        self.assertEqual(harnesses._with_newer_facts(project).project, "")

    def test_an_add_on_with_the_earlier_plan_limits_gets_home_env_and_store(self):
        """Review 063 round 3 #13: a signed add-on whose [plan_limits] has only rpc and argv."""
        import dataclasses
        codex = next(h for h in harnesses.built_in_adapters() if h.command == "codex")
        old = dataclasses.replace(codex, plan_limits=("codex-app-server", ("codex", "app-server"), "", ()))
        filled = harnesses._with_newer_facts(old).plan_limits
        self.assertEqual(filled[:2], ("codex-app-server", ("codex", "app-server")))     # its own
        self.assertEqual(filled[2:], codex.plan_limits[2:])
        self.assertEqual(filled[2], "CODEX_HOME")
        own = dataclasses.replace(codex, plan_limits=("codex-app-server", ("codex", "app-server"), "OTHER", ()))
        self.assertEqual(harnesses._with_newer_facts(own).plan_limits[2], "OTHER")
        self.assertIs(harnesses._with_newer_facts(codex), codex)

    def test_acp_metadata_merged_for_older_addons_and_fail_closed(self):
        import dataclasses
        claude = next(h for h in harnesses.built_in_adapters() if h.command == "claude")
        self.assertTrue(claude.acp)
        self.assertNotIn("project_enforced", claude.acp)
        # Empty dict via default_factory must be recognized as empty by _empty() and merged in _with_newer_facts
        old = dataclasses.replace(claude, acp={})
        self.assertTrue(harnesses._empty(old, "acp"))
        merged = harnesses._with_newer_facts(old)
        self.assertEqual(merged.acp, claude.acp)


if __name__ == "__main__":
    unittest.main()
