"""Offline and inert fixtures for native discovery."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agents
import connect
import discover
from discover import ACP, MCP, SKILLS
import inventory
import mcp_ctl
import skills_ctl
import skills_web


class DiscoveryTest(unittest.TestCase):
    def test_examples_are_local_in_all_eight_languages(self):
        for key, values in discover.TEXT.items():
            self.assertEqual(len(values), 8, key)
            self.assertTrue(all(values), key)
        with patch("netfetch.fetch", side_effect=AssertionError("unexpected network")):
            for lang in discover.LANGS:
                def tr(key):
                    return discover.translate(key, lang)
                rows = discover.inventory(inventory.Inventory(), [], [], [], tr)
                self.assertEqual([r.title for r in rows if r.matches(tr("invoices"), "All", "All", tr)],
                                 ["Filesystem"], lang)

    def test_saved_first_and_agent_detection(self):
        facts = inventory.Inventory(mcp=[inventory.McpServer("Invoices", agents=["test"])],
                                    skill_sets=[inventory.SkillSet("~/set", ["reports"])])
        agent = agents.Agent("test", "Test", "", installed=True)
        with patch("acp_detection.detect_agent_acp", return_value={"supported": True}):
            rows = list(discover.inventory(facts, [agent], [], [], str))
        self.assertEqual([r.source for r in rows[:2]], ["saved", "saved"])
        self.assertEqual([r.title for r in rows if r.matches("test", MCP, "Connected", str)], ["Invoices"])
        self.assertEqual([r.title for r in rows if r.matches("ACP", ACP, "On this PC", str)], ["Test"])

    def test_partial_failure_and_same_name(self):
        query = discover.Directories("pdf")
        query.receive(MCP, None)
        first = skills_web.Skill("PDF", "pdf", "one/repo")
        second = skills_web.Skill("PDF", "pdf", "two/repo")
        query.receive(SKILLS, ([first, first, second], ""))
        self.assertEqual(len(query.rows), 2)
        self.assertEqual(query.errors, {MCP})
        self.assertFalse(query.pending)

    def test_scoped_folder_consent_and_undo(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / '--write "$(touch sentinel)"'
            folder.mkdir()
            config = discover.filesystem(str(folder))
            self.assertEqual(config["args"][-4:], ["--read-only", "--confine-roots", "--", str(folder)])
            with self.assertRaises(ValueError):
                discover.filesystem(str(folder), True)
            self.assertEqual(discover.filesystem(str(folder), True, True)["args"][-3:],
                             ["--confine-roots", "--", str(folder)])
            for invalid in ("", "/", "--write", "relative"):
                with self.assertRaises(ValueError):
                    discover.filesystem(invalid)
            with patch.object(mcp_ctl, "HOME", Path(tmp)):
                proposal = mcp_ctl.plan("codex", "filesystem", entry=config)
                path = proposal.changes[0].path
                self.assertTrue(path.is_relative_to(tmp))
                self.assertFalse(path.exists())
                backup = connect.apply(proposal, Path(tmp) / "backup")
                self.assertIn("--read-only", path.read_text())
                connect.undo(backup)
                self.assertFalse(path.exists() and path.read_text())
            self.assertFalse((folder / "sentinel").exists())

    def test_individual_links_do_not_grant_future_skills(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "skills"
            mine = Path(tmp) / "mine"
            mine.mkdir()
            (folder / "one").mkdir(parents=True)
            (mine / "one").symlink_to(folder / "one")
            with patch.object(skills_ctl, "skill_dirs", return_value=[mine]):
                self.assertFalse(skills_ctl.reads_folder("test", str(folder)))
            with patch.object(skills_ctl, "skill_dirs", return_value=[folder]):
                self.assertTrue(skills_ctl.reads_folder("test", str(folder)))

    def test_separate_audit_identity_status_and_date(self):
        skill = skills_web.Skill("PDF", "pdf", "a/b")
        data = {"id": "a/b/pdf", "slug": "pdf", "source": "a/b", "audits": [
            {"provider": "one\u202e", "summary": "<img>\r\n" + "x" * 2048, "status": "unseen",
             "auditedAt": "2026-12-01T22:00:00Z"}]}
        with patch.object(skills_web, "_get", side_effect=lambda *a: json.dumps(data).encode()) as get:
            provider, verdict, date, summary = skills_web.audits(skill)[0]
            self.assertEqual((provider, verdict, date), ("one", "unknown", "2026-12-01"))
            self.assertLessEqual(len(summary), 601)
            get.assert_called_once_with("https://skills.sh/api/v1/skills/audit/a/b/pdf", 128 * 1024)
            self.assertFalse(skill.commit)
            data["source"] = "other/repo"
            with self.assertRaises(ValueError):
                skills_web.audits(skill)

    def test_instruction_preview_is_bounded_and_lists_executables(self):
        files = [("SKILL.md", b"a" * 18000, False), ("tool", b"fixture", True)]
        listing, instructions, truncated = skills_web.inspection(files)
        self.assertTrue(truncated)
        self.assertLessEqual(len(instructions), 16384)
        self.assertIn("+x", listing)

    def test_obsolete_search_cannot_replace_newer_results(self):
        import ai_popup
        from discover_page import DiscoverPage
        callbacks = []
        host = SimpleNamespace(query=SimpleNamespace(get_text=lambda: "pdf"), filter=lambda: None,
                               source=SimpleNamespace(set_selected=lambda _: None), render=lambda: None)
        with patch("discover_page.run", side_effect=lambda task, done: callbacks.append(done)):
            DiscoverPage.start_search(host)
            DiscoverPage.start_search(host)
        for callback in callbacks[:2]:
            callback(None)
        self.assertFalse(host.search.errors)
        self.assertEqual(host.search.pending, {MCP, SKILLS})
