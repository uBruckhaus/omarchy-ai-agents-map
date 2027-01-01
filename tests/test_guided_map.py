"""Offline regression fixtures for guided setup, context estimates and terminal selection."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
import agent_terminals
import ai_popup
import context_estimates
import desktop_omarchy as desktop
import discover
import inventory
import mcp_tools


class GuideTest(unittest.TestCase):
    def test_examples_prefixes_and_paths(self):
        facts = inventory.Inventory(mcp=[inventory.McpServer("Accounts", target="/records/myinvoices")])
        with patch("netfetch.fetch", side_effect=AssertionError("network")):
            for lang in discover.LANGS:
                def tr(key):
                    return discover.translate(key, lang)

                rows = list(discover.inventory(facts, [], [], [], tr))

                def results(text):
                    return [row.title for row in rows if row.matches(text, "All", "All", tr)]

                for key, task in discover.TASKS.items():
                    self.assertEqual(results(tr(task[0])), [key.title()], lang)
                self.assertEqual(results("Rechn"), ["Filesystem"])
                self.assertEqual(results("invoi"), ["Accounts", "Filesystem"])
                self.assertIsNone(discover.goal("review commits and organize files", tr))

    def test_cache_identity_and_detail_target(self):
        first = inventory.McpServer("notes", identity="one")
        second = inventory.McpServer("notes", id="notes~2", identity="two")
        host = SimpleNamespace(inventory=inventory.Inventory(mcp=[first, second]), open_mcp_details=Mock())
        host.server_action = ai_popup.AgentsMap.server_action.__get__(host)
        host.server_details_action = ai_popup.AgentsMap.server_details_action.__get__(host)
        host.toast = Mock()
        action = ai_popup.AgentsMap.details_opener(host, "mcp:notes~2")
        action()
        host.inventory.mcp[1] = inventory.McpServer("notes", id="notes~2", identity="replacement")
        action()
        host.toast.assert_called_once()
        host.open_mcp_details.assert_called_once_with("notes", server_id="notes~2")
        with tempfile.TemporaryDirectory() as tmp, patch.object(mcp_tools, "CACHE_DIR", Path(tmp)), \
                patch.object(mcp_tools, "ask", side_effect=AssertionError("server started")):
            data = dict(status="ok", identity="two", tools=[dict(name="read", description="é", params=["key"])])
            path = mcp_tools.cache_file(second.id)
            path.write_text(json.dumps(data))
            self.assertIsNone(context_estimates.tools(first).tokens)
            self.assertEqual(context_estimates.tools(second), context_estimates.Estimate(("read",), 3, False))
            del data["tools"][0]["params"]
            path.write_text(json.dumps(data))
            self.assertTrue(context_estimates.tools(second).partial)
            second.identity = "changed"
            self.assertIsNone(context_estimates.tools(second).tokens)
            path.write_text('{"status":"ok","identity":"changed","tools":[false]}')
            self.assertIsNone(context_estimates.tools(second).tokens)

    def test_corrupt_metadata_is_not_rendered(self):
        server = inventory.McpServer("notes", identity="one")
        with tempfile.TemporaryDirectory() as tmp, patch.object(mcp_tools, "CACHE_DIR", Path(tmp)):
            path = mcp_tools.cache_file(server.id)
            for bad in ({"name": "a" * 101}, {"description": "\ud800"}, {"params": ["\0"]},
                        {"params": ["k"] * 41}, {"description": "x" * 401}):
                tool = {"name": "read", "description": "Read a note", **bad}
                path.write_text(json.dumps(dict(identity="one", status="ok", tools=[tool])))
                self.assertIsNone(mcp_tools.for_server(server))
            path.write_text("[" * 2000 + "]" * 2000)
            self.assertIsNone(mcp_tools.for_server(server))
            path.unlink()
            path.symlink_to(Path(tmp, "elsewhere"))
            path.write_text(json.dumps(dict(identity="one", status="ok", tools=[])))
            self.assertIsNone(mcp_tools.for_server(server))

    def test_nested_skills_and_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = inventory.SkillSet(tmp, ["review"])
            for name in ("code", "text"):
                path = Path(tmp, name, "review")
                path.mkdir(parents=True)
                (path / "SKILL.md").write_text("---\ndescription: Check " + name + "\n---\n")
            result = context_estimates.skills(group)
            self.assertEqual(result.names, ("code/review", "text/review"))
            self.assertFalse(result.partial)
            (path / "SKILL.md").write_text("x" * 17000)
            self.assertTrue(context_estimates.skills(group).partial)


class TerminalTest(unittest.TestCase):
    def test_focus_requires_same_unique_window_and_session(self):
        item = agent_terminals.Instance(10, "window", window=20, started=111, address="0xbee")
        client = dict(pid=20, mapped=True, address="0xbee")
        with patch.object(desktop, "_clients") as clients, patch.object(desktop, "_dispatch", return_value=True) as send, \
                patch.object(agent_terminals, "ancestors", return_value=[15, 20]) as chain, \
                patch.object(agent_terminals, "on_terminal", return_value=True) as tty, \
                patch.object(agent_terminals, "alive", return_value=True) as alive:
            for rows in ([], [client, client], [dict(client, address="0xaaa")], [dict(client, mapped=False)],
                         [dict(client, hidden=True)], [dict(client, address='0xbee"')], [dict(client, address="0xbe\r\n")],
                         [dict(client, address="0xbee$(echo bad)")], [dict(client, address="<img>")]):
                clients.return_value = rows
                self.assertFalse(desktop.focus_terminal(item))
            clients.return_value = [client]
            chain.return_value = [15]
            self.assertFalse(desktop.focus_terminal(item))
            chain.return_value = [15, 20]
            tty.return_value = False
            self.assertFalse(desktop.focus_terminal(item))
            tty.return_value = True
            alive.return_value = False
            self.assertFalse(desktop.focus_terminal(item))
            send.assert_not_called()
            alive.return_value = True
            self.assertTrue(desktop.focus_terminal(item))
            alive.assert_called_with(10, 111)
            send.assert_called_once_with('hl.dsp.focus({ window = "address:0xbee" })')

    def test_embedded_pane_reused_only_while_current(self):
        pane = SimpleNamespace(pid=42, running=True)
        host = SimpleNamespace(sessions={"test": pane}, show_terminal=Mock(), toast=Mock(), start_agent=Mock())
        agent = SimpleNamespace(command="test")
        for pid in (42, 43):
            ai_popup.AgentsMap.open_terminal_choice(host, agent, "here", (pane, pid))
        host.show_terminal.assert_called_once_with("test")
        host.start_agent.assert_not_called()
        host.toast.assert_called_once()
