"""2.3.5: no prompt text in any process's arguments (other local accounts read /proc/<pid>/cmdline),
as Maprisma 2.2.4. Look-ups, asks and project runs take the prompt on stdin (agy as one stream-json
user event) or, for an agent that cannot read stdin, from a private file argv only names; a task's
text waits in a private file named by a keyed hash. Tables that would still put "{prompt}" into argv
are left out (fail closed) and never filled in from the app's own adapters. Never runs an agent."""

import dataclasses
import hashlib
import os
import stat
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import isolate  # noqa: E402
import adapter_data  # noqa: E402
import agent_profiles  # noqa: E402
import ai_helper  # noqa: E402
import first_agent  # noqa: E402
import harnesses  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PROMPTS = ("{prompt}", "{prompt_file}", "{prompt_file_instruction}")
SECRET = "my private project brief"


def facts(command: str) -> dict:
    return tomllib.loads((ROOT / f"adapters/{command}.toml").read_text())


class BuiltInAdaptersTest(unittest.TestCase):
    def test_no_built_in_table_puts_the_prompt_into_argv(self):
        for path in sorted((ROOT / "adapters").glob("*.toml")):
            data = tomllib.loads(path.read_text())
            with self.subTest(adapter=path.name):
                self.assertEqual(adapter_data.argv_prompt_tables(data), [])
                harness = adapter_data.load(path)
                self.assertEqual(harness.refused, ())
                self.assertFalse(any("{prompt}" in a for a in harness.ask + harness.research))
                for phase in adapter_data.PROJECT_PHASES:
                    argv = data.get("project", {}).get(phase, [])
                    self.assertFalse(any("{prompt}" in a for a in argv), (phase, argv))
                if harness.task:
                    self.assertNotIn("{prompt}", harness.task)
                    self.assertEqual(sum(a in PROMPTS[1:] for a in harness.task), 1)

    def test_the_stdin_forms_per_agent(self):
        # As Maprisma 2.2.4: claude, codex, hermes, pi, copilot on stdin; agy as stream-json; goose and
        # opencode by prompt file.
        self.assertIs(facts("claude")["ask"]["stdin"], True)
        self.assertEqual(facts("codex")["ask"]["argv"][-1], "-")
        self.assertEqual(facts("hermes")["ask"]["argv"][:5], ["hermes", "chat", "--query-file", "-", "--oneshot"])
        self.assertIs(facts("pi")["ask"]["stdin"], True)
        self.assertEqual(facts("opencode")["ask"]["argv"], ["opencode", "run", "{prompt_file_instruction}"])
        for command in ("claude", "codex"):
            self.assertIs(facts(command)["research"]["stdin"], True)
            self.assertEqual(facts(command)["task"]["argv"], [command, "{prompt_file_instruction}"])
        for command in ("claude", "codex", "copilot", "pi"):
            self.assertIs(facts(command)["project"]["stdin"], True, command)
        agy = facts("agy")["project"]
        self.assertEqual(agy["stdin"], "agy-stream-json")
        self.assertEqual(agy["plan"][-4:], ["--input-format", "stream-json", "--output-format", "stream-json"])
        goose = facts("goose")["project"]
        self.assertNotIn("stdin", goose)
        self.assertEqual(goose["plan"][-2:], ["-i", "{prompt_file}"])
        self.assertEqual(harnesses.get("claude").ask_stdin, True)
        self.assertEqual(harnesses.get("opencode").ask_stdin, False)


class RefusedTablesTest(unittest.TestCase):
    def test_tables_with_the_prompt_in_argv_are_left_out(self):
        data = facts("claude")
        data["ask"] = {"argv": ["claude", "-p", "{prompt}"]}
        data["research"] = {"argv": ["claude", "-p", "{prompt}"], "output": "claude-json"}
        data["project"] = dict(data["project"], stdin=None)
        data["project"].pop("stdin")
        data["project"]["plan"] = data["project"]["plan"] + ["{prompt}"]
        self.assertEqual(adapter_data.argv_prompt_tables(data), ["ask", "research", "project"])
        harness = adapter_data.harness(data, "agent-claude/agent.toml", adapter_data.hooks_module("claude"))
        self.assertEqual(harness.refused, ("ask", "research", "project"))
        self.assertEqual((harness.ask, harness.research, harness.project), ((), (), ""))

    def test_other_unsafe_forms_are_refused_too(self):
        base = {"command": "x", "name": "X"}
        for table, value in (("ask", {"argv": ["x", "--q={prompt_file}"]}),               # inside a word
                             ("ask", {"argv": ["x", "{prompt_file}"], "stdin": True}),      # both
                             ("ask", {"argv": ["x"]}),                                      # neither
                             ("ask", {"argv": ["x"], "stdin": "base64"}),
                             ("research", {"argv": ["x", "{prompt_file_instruction}"]}),
                             ("research", {"argv": ["x"], "stdin": False}),
                             ("project", {"plan": ["x", "{prompt_file}", "{prompt_file}"]}),
                             ("project", {"plan": ["x"], "run": ["x", "{prompt_file}"]})):
            with self.subTest(table=table, value=value):
                self.assertEqual(adapter_data.argv_prompt_tables({**base, table: value}), [table])
        ok = {**base, "ask": {"argv": ["x", "{prompt_file_instruction}"]}, "research": {"argv": ["x"]},
              "project": {"plan": ["x", "-i", "{prompt_file}"], "run": ["x", "-i", "{prompt_file}"]}}
        # research without stdin = true but nothing in argv: an add-on signed before (Maprisma 0.14.3,
        # bundled here) whose look-up already read stdin; kept.
        self.assertEqual(adapter_data.argv_prompt_tables(ok), [])
        adapter_data.check(ok, "x.toml")

    def test_a_refused_table_is_not_filled_in_from_the_apps_own(self):
        data = facts("claude")
        data["research"] = {"argv": ["claude", "-p", "{prompt}"], "output": "text"}
        data["project"] = dict(data["project"])
        data["project"].pop("stdin")
        data["project"]["plan"] = data["project"]["plan"] + ["{prompt}"]
        old = adapter_data.harness(data, "agent-claude/agent.toml", adapter_data.hooks_module("claude"))
        merged = harnesses._with_newer_facts(old)
        self.assertEqual((merged.research, merged.project), ((), ""))
        own = harnesses.get("claude")
        self.assertNotEqual((own.research, own.project), ((), ""))      # the app's own still has them

    def test_a_task_with_the_old_placeholder_is_kept(self):
        data = facts("claude")
        data["task"] = {"argv": ["claude", "{prompt}"]}                  # an add-on signed before 2.3.5
        harness = adapter_data.harness(data, "agent-claude/agent.toml", adapter_data.hooks_module("claude"))
        self.assertEqual(harness.task, ("claude", "{prompt}"))           # means the instruction, never the text


@unittest.skipUnless(__import__("shutil").which("ssh-keygen"), "needs OpenSSH's ssh-keygen")
class BundledAddonTest(unittest.TestCase):
    def test_the_bundled_addons_are_signed_again_and_keep_every_part(self):
        import tomllib
        import addon_api
        import addons
        for folder in sorted((ROOT / "addons").iterdir()):
            with self.subTest(addon=folder.name):
                self.assertEqual(addons.verify(folder).reason, "")
                if (folder / "agent.toml").exists():
                    data = tomllib.loads((folder / "agent.toml").read_text())
                    self.assertEqual(adapter_data.argv_prompt_tables(data), [])
                    self.assertFalse(any("{prompt}" in a for t in ("ask", "research", "task")
                                         for a in data.get(t, {}).get("argv", [])))
        hooks = addon_api.Hooks()
        try:
            result = addons.load_all({"agent-claude"}, dirs=(ROOT / "addons",), hooks=hooks)
            claude = next(a for a in result if a.id == "agent-claude")
            self.assertEqual((claude.state, claude.version), ("loaded", "0.14.4"))
            self.assertNotIn(addons.PROMPT_ARGV_REASON, claude.reason)
            harness = harnesses.get("claude")
            self.assertNotEqual(harness.ask, ())                        # kept: the prompt on stdin
            self.assertFalse(any("{prompt" in a for a in harness.ask + harness.research))
            self.assertEqual(harness.task, ("claude", "{prompt_file_instruction}"))
        finally:
            addons.load_all(set(), dirs=(), hooks=hooks)

    def test_an_addon_signed_before_2_3_5_loses_only_its_prompt_in_ask(self):
        # tests/fixtures/agent-claude-0.14.3: the claude add-on as bundled up to 2.3.4, signature intact
        import shutil
        import addon_api
        import addons
        hooks = addon_api.Hooks()
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(ROOT / "tests" / "fixtures" / "agent-claude-0.14.3", Path(tmp) / "agent-claude")
            try:
                result = addons.load_all({"agent-claude"}, dirs=(Path(tmp),), hooks=hooks)
                claude = next(a for a in result if a.id == "agent-claude")
                self.assertEqual((claude.state, claude.version), ("loaded", "0.14.3"))
                self.assertIn(addons.PROMPT_ARGV_REASON, claude.reason)
                harness = harnesses.get("claude")
                self.assertEqual(harness.ask, ())                       # its ask had {prompt}: left out
                self.assertNotEqual(harness.research, ())               # its look-up reads stdin already
                self.assertFalse(any("{prompt" in a for a in harness.research))
                self.assertEqual(harness.task, ("claude", "{prompt}"))  # the instruction (old placeholder)
            finally:
                addons.load_all(set(), dirs=(), hooks=hooks)


class LookUpTest(unittest.TestCase):
    def test_the_look_up_reads_its_prompt_from_stdin(self):
        with mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"):
            argv = agent_profiles.research_command("codex", SECRET, Path("/s.json"))
        self.assertFalse(any(SECRET in a for a in argv))
        self.assertEqual(argv[-2:], ["/s.json", "-"])
        self.assertEqual(agent_profiles.research_input("codex", SECRET + "\x00"), SECRET.encode())
        old = dataclasses.replace(harnesses.get("codex"), research=("codex", "exec", "{prompt}"))
        with mock.patch.object(harnesses, "get", return_value=old), self.assertRaises(ValueError):
            agent_profiles.research_command("codex", SECRET, Path("/s.json"))


class Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        isolate.desktop_in(self, self.home)
        patcher = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.home / "cache")})
        patcher.start()
        self.addCleanup(patcher.stop)


class TaskFileTest(Home):
    def test_the_name_is_a_keyed_hash(self):
        path = ai_helper.task_prompt_path(SECRET)
        self.assertEqual(path, ai_helper.task_prompt_path(SECRET))            # preview and apply agree
        self.assertNotEqual(path.stem, hashlib.sha256(SECRET.encode()).hexdigest()[:32])
        self.assertRegex(path.name, r"^[0-9a-f]{32}\.md$")

    def test_the_file_is_private_and_never_written_through_a_link(self):
        path = ai_helper.task_prompt_path(SECRET + "\x00")          # the name of what the caller passes
        path.parent.mkdir(parents=True, mode=0o755)
        target = self.home / "elsewhere"
        target.write_text("keep")
        path.symlink_to(target)
        ai_helper.write_task_prompt(SECRET + "\x00")
        self.assertEqual((target.read_text(), path.read_text()), ("keep", SECRET))
        self.assertFalse(path.is_symlink())
        self.assertEqual((stat.S_IMODE(path.parent.lstat().st_mode), stat.S_IMODE(path.lstat().st_mode)),
                         (0o700, 0o600))

    def test_a_linked_task_folder_is_refused(self):
        folder = ai_helper.task_prompt_path(SECRET).parent
        folder.parent.mkdir(parents=True)
        elsewhere = self.home / "outside"
        elsewhere.mkdir(mode=0o755)
        folder.symlink_to(elsewhere)
        with self.assertRaises(OSError):
            ai_helper.write_task_prompt(SECRET)
        self.assertEqual((list(elsewhere.iterdir()), stat.S_IMODE(elsewhere.stat().st_mode)), ([], 0o755))

    def test_old_task_files_are_pruned(self):
        old = ai_helper.task_prompt_path("old task")
        ai_helper.write_task_prompt("old task")
        day_ago = __import__("time").time() - 2 * 24 * 3600
        os.utime(old, (day_ago, day_ago))
        ai_helper.write_task_prompt(SECRET)
        self.assertFalse(old.exists())
        self.assertTrue(ai_helper.task_prompt_path(SECRET).exists())

    def test_task_argv_never_holds_the_text(self):
        with mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"):
            argv = ai_helper.task_argv("claude", SECRET)
        self.assertEqual(argv[-1], ai_helper.task_instruction(SECRET))
        self.assertFalse(any(SECRET in a for a in argv))


class TaskTabTest(Home):
    def test_the_task_file_is_written_before_the_tab_starts(self):
        try:
            import install_dialog
        except Exception as error:                      # no GTK here
            self.skipTest(f"needs GTK: {error}")
        import types
        tabs = []
        fake = types.SimpleNamespace(rule_allows=lambda *a: True, task_agent=lambda: "claude", agent_list=[],
                                     toast=lambda *a: tabs.append(("toast", a)), sessions={},
                                     back_to_here=lambda: None,
                                     open_command_tab=lambda *a, **kw: tabs.append(("tab", kw["argv"])))
        with mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"), \
                mock.patch("agent_details.details_for", side_effect=OSError), \
                mock.patch("ai_protocol.Entry"), mock.patch("terminal_pane.vte", return_value=object()):
            self.assertTrue(install_dialog.InstallDialog.do_with_agent(fake, "updates:x", "Update", SECRET))
        (kind, argv), = tabs
        self.assertEqual(kind, "tab")
        self.assertFalse(any(SECRET in a for a in argv))
        path = ai_helper.task_prompt_path(SECRET)
        self.assertEqual(argv[-1], ai_helper.task_instruction(SECRET))
        self.assertEqual((path.read_text(), stat.S_IMODE(path.stat().st_mode)), (SECRET, 0o600))


class FirstAgentTest(unittest.TestCase):
    def test_the_test_question_is_never_in_argv(self):
        with mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"):
            claude = first_agent.verify_argv("claude")
            opencode = first_agent.verify_argv("opencode")
            hermes = first_agent.verify_argv("hermes")
        self.assertNotIn(first_agent.TEST_PROMPT, claude)
        self.assertEqual(first_agent.verify_input("claude"), first_agent.TEST_PROMPT.encode())
        self.assertIn(f"Your task is in ./{first_agent.TEST_PROMPT_FILE}. Read that file and follow it.", opencode)
        self.assertIsNone(first_agent.verify_input("opencode"))
        self.assertNotIn("{effort}", hermes)
        self.assertFalse(any(first_agent.TEST_PROMPT in a for a in hermes))


class StdinWriterTest(Home):
    """agy review r1 Low: read_bounded_output closes the program's stdin also after a broken pipe,
    and all stdin prompt writers drop NULs and replace lone surrogates instead of raising UnicodeEncodeError."""

    def test_stdin_is_closed_when_the_program_ends_early(self):
        import subprocess
        import time
        import ai_core
        made = []
        popen = subprocess.Popen

        def remember(*args, **kwargs):
            made.append(popen(*args, **kwargs))
            return made[-1]
        with mock.patch("subprocess.Popen", side_effect=remember):
            ai_core.read_bounded_output(["true"], 4096, 10, stdin=b"x" * (4 << 20))
        end = time.monotonic() + 5
        while not made[0].stdin.closed and time.monotonic() < end:
            time.sleep(0.02)
        self.assertTrue(made[0].stdin.closed)

    def test_all_stdin_writers_drop_nuls_and_replace_lone_surrogates(self):
        import local_helper
        import provider_config
        import skill_update
        import smart_card
        dirty = "hello\x00world\ud800end"
        expected = b"helloworld?end"
        seen = []

        def fake_run(argv, **kwargs):
            seen.append(kwargs.get("stdin"))
            return b"---\nname: demo\n---\nbody\n", True

        with mock.patch.object(agent_profiles, "WORK_DIR", self.home / "work"), \
                mock.patch.object(skill_update, "WORK_DIR", self.home / "work"), \
                mock.patch("shutil.which", lambda name: f"/usr/bin/{name}"):
            # 1. ai_helper.advise (2.4.0: one chat request to the model server, the prompt in its JSON body)
            cand = local_helper.Candidate("llamacpp", "llama.cpp", 8080, "gemma")
            sent = []

            def fake_http(method, port, path, body=None, **_kwargs):
                sent.append(body)
                return 200, {"choices": [{"message": {"content": "ok"}}]}
            with mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state")}), \
                    mock.patch("plugin_ai.local_http", side_effect=fake_http):
                ai_helper.advise(cand, "test", dirty)
            self.assertEqual(sent[-1]["messages"][-1]["content"].encode(), expected)

            # 2. smart_card.run_rewrite
            smart_card.run_rewrite("claude", dirty, run=fake_run)
            self.assertEqual(seen[-1], expected)

            # 3. provider_config._ask_without_tools
            with mock.patch.object(ai_helper, "_bounded", side_effect=fake_run):
                provider_config._ask_without_tools("claude", dirty)
            self.assertEqual(seen[-1], expected)

            # 4. skill_update.rewrite
            skill_dir = self.home / "skill"
            skill_dir.mkdir()
            skill_file = skill_dir / "SKILL.md"
            skill_file.write_text("---\nname: demo\n---\nbody\n")
            tools = {"status": "ok", "server": "srv", "tools": [{"name": "t", "description": dirty}]}
            skill_update.rewrite(skill_file, "srv", tools, {"claude"}, run=fake_run)
            self.assertNotIn(b"\x00", seen[-1])
            self.assertIn(b"helloworld?end", seen[-1])


if __name__ == "__main__":
    unittest.main()
