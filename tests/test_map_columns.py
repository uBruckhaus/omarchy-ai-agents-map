"""Saved column controls, stable sorting and read-only content summaries."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import graph
import map_columns
import skills_ctl
from test_map_cards import Cards, built


class PriorityTest(unittest.TestCase):
    def test_priority_does_not_change_manual_order_filter_or_pins(self):
        view = Cards(built(("z", "a", "c"), [("agent:pi", "mcp:c")]))
        view.graph.link("agent:pi", "mcp:z", "offer")
        view.priority_columns = {0}
        view.connected_ids = map_columns.connected(view.graph)
        view.pinned = {"mcp:z"}
        view.keep_order()
        manual = ["mcp:z", "mcp:a", "mcp:c"]
        self.assertEqual(view.order["mcp"], manual)
        self.assertEqual([n.id for n in view.groups(0)[0]], ["mcp:c", "mcp:z", "mcp:a"])
        view.used_only.add("mcp")
        self.assertEqual([n.id for n in view.card_nodes("mcp", view.groups(0)[0])], ["mcp:c", "mcp:z"])
        view.reorder("mcp:c", 0)
        self.assertEqual(view.order["mcp"], manual)
        host = SimpleNamespace(side_map=view, setup_focus={"mcp"})
        self.assertEqual(map_columns.focused(host, 0, manual, str), ["mcp:c", "mcp:z", "mcp:a"])
        view.priority_columns.clear()
        self.assertEqual([n.id for n in view.groups(0)[0]], manual)

    def test_models_use_real_connections_not_listings(self):
        data = graph.Graph()
        for name in ("spare", "chosen", "other"):
            data.add(graph.Node(name, 3, name, kind="model", group="folder"))
            data.link("runtime:local", name, "serves")
        data.link("agent:test", "chosen", "default")
        view = SimpleNamespace(priority_columns={3}, connected_ids=map_columns.connected(data))
        self.assertEqual([n.id for n in map_columns.ordered(view, 3, data.nodes)], ["chosen", "spare", "other"])

    def test_serialized_widths_are_bounded_and_independent(self):
        priority, widths = map_columns.preferences({"priority_columns": [True, -1, 0, 3, 4, "1"],
                                                    "widths": {"0": 340, "1": 9999, "2": True, "3": "180"}})
        self.assertEqual(priority, {0, 3})
        self.assertEqual(widths, {0: 340})
        view = Cards(built())
        view.column_widths = widths
        view.layout(1200, 900)
        self.assertEqual(view.boxes["mcp:beta"][2], 340)
        self.assertNotEqual(view.boxes["agent:pi"][2], 340)


class ContentTest(unittest.TestCase):
    def test_summary_does_not_count_links_and_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "category/review/scripts"
            folder.mkdir(parents=True)
            (folder / "test").write_bytes(b"xyz")
            (folder / "link").symlink_to(root)
            (root / "category/review/assets").symlink_to(folder)
            results, partial = skills_ctl.content_summary(tmp, "category/review")
            self.assertTrue(partial)
            self.assertEqual(results["scripts"], (1, 3))
            self.assertEqual(results["assets"], (0, 0))
            self.assertEqual(skills_ctl.content_summary(tmp, "../elsewhere"), ({}, True))
            for i in range(520):
                (folder / str(i)).touch()
            results, partial = skills_ctl.content_summary(tmp, "category/review")
            self.assertTrue(partial)
            self.assertLessEqual(results["scripts"][0], 512)
