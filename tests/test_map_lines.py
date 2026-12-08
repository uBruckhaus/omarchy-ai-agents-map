"""Which lines on the map can be grabbed: an agent's line to a local LLM, and a local LLM's line to
a model that agents use (moving it switches those agents to another model)."""

import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
import graph  # noqa: E402
import map_view  # noqa: E402


def fake_map():
    g = graph.Graph()
    for node in (graph.Node("agent:pi", 1, "Pi", "", "agent"), graph.Node("agent:dsh", 1, "DeepSeek Harness", "", "agent"),
                 graph.Node("runtime:llamacpp", 2, "llama.cpp", "", "runtime"),
                 graph.Node("model:runtime:llamacpp:gemma", 3, "gemma", "", "model"),
                 graph.Node("model:runtime:llamacpp:qwen", 3, "qwen", "", "model"),
                 graph.Node("model:runtime:llamacpp:tts", 3, "tts", "", "model")):
        g.add(node)
    for source, target, kind in (("agent:pi", "runtime:llamacpp", "uses"), ("agent:dsh", "runtime:llamacpp", "uses"),
                                 ("runtime:llamacpp", "model:runtime:llamacpp:gemma", "serves"),
                                 ("runtime:llamacpp", "model:runtime:llamacpp:qwen", "serves"),
                                 ("runtime:llamacpp", "model:runtime:llamacpp:tts", "serves"),
                                 ("agent:pi", "model:runtime:llamacpp:gemma", "default"),
                                 ("agent:dsh", "model:runtime:llamacpp:qwen", "default")):
        g.link(source, target, kind)
    view = types.SimpleNamespace(graph=g, link=None, outside={}, usage=None, folded=set())
    for name in ("kind_of", "model_users", "movable_edge", "link_target_ok", "model_busy", "loaded_edge"):
        setattr(view, name, types.MethodType(getattr(map_view.MapView, name), view))
    view.model_state = lambda node, use=None: None
    return view, g


class MapLinesTest(unittest.TestCase):
    def test_model_lines_in_use_can_be_grabbed(self):
        view, g = fake_map()
        lines = {(e.source, e.target): view.movable_edge(e) for e in g.edges}
        self.assertTrue(lines[("runtime:llamacpp", "model:runtime:llamacpp:qwen")])
        self.assertTrue(lines[("runtime:llamacpp", "model:runtime:llamacpp:gemma")])
        self.assertFalse(lines[("runtime:llamacpp", "model:runtime:llamacpp:tts")])      # nobody uses it
        self.assertTrue(lines[("agent:pi", "runtime:llamacpp")])
        self.assertEqual(view.model_users("runtime:llamacpp", "model:runtime:llamacpp:qwen"), ["agent:dsh"])

    def test_a_model_line_moves_to_another_model_of_the_same_llm(self):
        view, _g = fake_map()
        view.link = {"remodel": "model:runtime:llamacpp:qwen"}
        self.assertTrue(view.link_target_ok("runtime:llamacpp", "model:runtime:llamacpp:gemma"))
        self.assertFalse(view.link_target_ok("runtime:llamacpp", "model:runtime:llamacpp:qwen"))   # itself
        self.assertFalse(view.link_target_ok("runtime:llamacpp", "agent:pi"))


class HooksTest(unittest.TestCase):
    """A selected box shows an orange hook on each of its lines that can be moved or removed."""

    def hooked(self, selected, picked=None):
        view, g = fake_map()
        view.selected, view.selected_edge = list(selected), picked
        view.boxes = {n.id: (0, 0, 10, 10) for n in g.nodes}
        view.edge_points = lambda e: (0, 0, 100 if e.target.endswith("gemma") else 200, 50)
        for name in ("hooked_edges", "hook_at"):
            setattr(view, name, types.MethodType(getattr(map_view.MapView, name), view))
        return view, {(e.source, e.target) for e in view.hooked_edges()}

    def test_nothing_selected_no_hooks(self):
        self.assertEqual(self.hooked([])[1], set())

    def test_an_agent_shows_hooks_on_its_movable_lines(self):
        self.assertEqual(self.hooked(["agent:pi"])[1], {("agent:pi", "runtime:llamacpp")})   # its default line has none

    def test_a_local_llm_shows_hooks_on_models_in_use_only(self):
        self.assertEqual(self.hooked(["runtime:llamacpp"])[1],
                         {("agent:pi", "runtime:llamacpp"), ("agent:dsh", "runtime:llamacpp"),
                          ("runtime:llamacpp", "model:runtime:llamacpp:gemma"),
                          ("runtime:llamacpp", "model:runtime:llamacpp:qwen")})        # tts: nobody uses it

    def test_a_hook_is_found_at_its_lines_end(self):
        view, _hooked = self.hooked(["model:runtime:llamacpp:gemma"])
        self.assertEqual(view.hook_at(102, 49), ("runtime:llamacpp", "model:runtime:llamacpp:gemma"))
        self.assertIsNone(view.hook_at(150, 50))


class LoadedTest(unittest.TestCase):
    def test_a_loaded_model_nobody_uses_can_be_grabbed(self):
        view, g = fake_map()
        line = next(e for e in g.edges if e.target == "model:runtime:llamacpp:tts" and e.kind == "serves")
        self.assertFalse(view.movable_edge(line))                     # not loaded, nobody uses it
        view.model_state = lambda node, use=None: "loaded" if node.label == "tts" else None
        self.assertTrue(view.movable_edge(line))                      # loaded: unload it, or load another


class OnlineTest(unittest.TestCase):
    def test_online_models_and_providers(self):
        view, g = fake_map()
        for node in (graph.Node("agent:claude", 1, "Claude Code", "", "agent"),
                     graph.Node("cloud:anthropic", 2, "Anthropic", "", "cloud"),
                     graph.Node("model:cloud:anthropic:opus", 3, "opus", "", "model"),
                     graph.Node("model:cloud:anthropic:sonnet", 3, "sonnet", "", "model")):
            g.add(node)
        for source, target, kind in (("agent:claude", "cloud:anthropic", "uses"),
                                     ("cloud:anthropic", "model:cloud:anthropic:opus", "serves"),
                                     ("cloud:anthropic", "model:cloud:anthropic:sonnet", "serves"),
                                     ("agent:claude", "model:cloud:anthropic:opus", "default")):
            g.link(source, target, kind)
        view.selected = ["agent:claude"]
        view.model_pick = types.MethodType(map_view.MapView.model_pick, view)
        view.pick_for = types.MethodType(map_view.MapView.pick_for, view)
        self.assertEqual(view.model_pick("model:cloud:anthropic:sonnet"), ("agent:claude", "cloud:anthropic", "sonnet"))
        line = next(e for e in g.edges if e.target == "model:cloud:anthropic:opus" and e.kind == "serves")
        self.assertTrue(view.movable_edge(line))
        next(n for n in g.nodes if n.id == "agent:claude").status = "running"
        self.assertEqual(view.model_busy("cloud:anthropic", "model:cloud:anthropic:opus"), [])   # next start
        provider = next(e for e in g.edges if e.target == "cloud:anthropic" and e.kind == "uses")
        self.assertTrue(view.movable_edge(provider))                                  # drag away: sign out
        self.assertTrue(view.link_target_ok("agent:pi", "cloud:anthropic"))           # draw: sign in
        # Only online models actually in use get a connection line; available-only choices have none.
        view.online_model_in_use = types.MethodType(map_view.MapView.online_model_in_use, view)
        view.node_used = types.MethodType(map_view.MapView.node_used, view)
        view.pinned = []
        view.defaults = {e.target for e in g.edges if e.kind == "default"}
        view.active = map_view.MapView.active_paths(g)
        active_edges = {i for s in view.active.values() for i in s}
        nodes = {n.id: n for n in g.nodes}
        opus_i, opus_e = next((i, e) for i, e in enumerate(g.edges)
                              if e.target == "model:cloud:anthropic:opus" and e.kind == "serves")
        sonnet_i, sonnet_e = next((i, e) for i, e in enumerate(g.edges)
                                  if e.target == "model:cloud:anthropic:sonnet" and e.kind == "serves")
        self.assertTrue(view.online_model_in_use(opus_i, opus_e, nodes, active_edges))
        self.assertFalse(view.online_model_in_use(sonnet_i, sonnet_e, nodes, active_edges))
        self.assertTrue(view.node_used("model:cloud:anthropic:opus"))
        self.assertFalse(view.node_used("model:cloud:anthropic:sonnet"))


class AttachTest(unittest.TestCase):
    def test_a_line_from_a_local_llm_to_its_model(self):
        view, _g = fake_map()
        self.assertTrue(view.link_target_ok("runtime:llamacpp", "model:runtime:llamacpp:tts"))
        self.assertFalse(view.link_target_ok("runtime:llamacpp", "model:runtime:other:x"))        # not its model
        self.assertFalse(view.link_target_ok("model:runtime:llamacpp:tts", "runtime:llamacpp"))   # from the model: no


class BusyTest(unittest.TestCase):
    def test_free_only_when_nothing_uses_it(self):
        view, g = fake_map()
        view.model_state = lambda node, use=None: None
        self.assertEqual(view.model_busy("runtime:llamacpp", "model:runtime:llamacpp:qwen"), [])
        next(n for n in g.nodes if n.id == "agent:dsh").status = "running"
        self.assertEqual(view.model_busy("runtime:llamacpp", "model:runtime:llamacpp:qwen"), ["DeepSeek Harness"])
        view.model_state = lambda node, use=None: "loaded" if node.label == "gemma" else None
        self.assertEqual(view.model_busy("runtime:llamacpp", "model:runtime:llamacpp:gemma"), [])   # only loaded
        view.outside = {"runtime:llamacpp": {"model:runtime:llamacpp:tts": "in use · Video Trans"}}
        self.assertEqual(view.model_busy("runtime:llamacpp", "model:runtime:llamacpp:tts"), ["in use · Video Trans"])


if __name__ == "__main__":
    unittest.main()
