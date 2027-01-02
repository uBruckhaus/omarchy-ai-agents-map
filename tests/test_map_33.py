"""Offline GTK map preferences, comparison boundaries and exact catalog matches."""
import os
from pathlib import Path
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gdk
import ai_core
import flutter_map_editor
import i18n
import inventory
import local_replay as replay
import map_view
import mcp_catalog
import mcp_ctl
import settings_pages
import skills_ctl


class ReplayTest(unittest.TestCase):
    def setUp(self):
        self.targets = [replay.Target("ollama", name, "rev") for name in ("red", "blue")]
        self.cancel = Event()

    def test_text_limits(self):
        for limit in (4096, 8192):
            for bad in ("", " ", "x\x00", "\ud800", "right\u202eleft", "a" * (limit + 1)):
                self.assertFalse(replay.valid_text(bad, limit))
            self.assertTrue(replay.valid_text("🍋" * (limit // 2), limit))
            self.assertFalse(replay.valid_text("🍋" * (limit // 2) + "a", limit))

    def test_exact_answer_limit_and_explicit_cost(self):
        answers = ["🍋" * 4096, "a" * 8193]
        def serve(method, port, path, body, **kwargs):
            self.assertTrue(kwargs["own_only"])
            self.assertEqual((method, port, path), ("POST", 11434, "/v1/chat/completions"))
            self.assertEqual(body["messages"], [{"role": "user", "content": "a" * 4096}])
            self.assertEqual(body["max_tokens"], 512)
            return 200, {"choices": [{"message": {"content": answers.pop(0)}}], "usage": {"cost": 0.02}}
        with patch.object(replay, "loaded", return_value=self.targets), patch("plugin_ai.local_http", serve):
            first, second = replay.compare("a" * 4096, self.targets, self.cancel)
            self.assertEqual(first[1], "🍋" * 4096)
            self.assertEqual(first[3], 0.02)
            self.assertIsNone(second[1])

    def test_no_send_after_cancel_or_change(self):
        with patch("plugin_ai.local_http") as send, patch.object(replay, "loaded", return_value=self.targets) as scan:
            for n in (0, 1, 7):
                with self.assertRaises(ValueError):
                    replay.compare("task", [replay.Target("ollama", str(i), "") for i in range(n)], self.cancel)
            for text in ("x" * 4097, "\0", " "):
                with self.assertRaises(ValueError):
                    replay.compare(text, self.targets, self.cancel)
            with self.assertRaises(ValueError):
                replay.compare("task", self.targets[:1] * 2, self.cancel)
            scan.side_effect = [self.targets, self.targets, []]
            self.assertEqual(replay.compare("task", self.targets, self.cancel), [])
            scan.side_effect = OSError("closed")
            self.assertEqual(replay.compare("task", self.targets, self.cancel), [])
            self.cancel.set()
            self.assertEqual(replay.compare("task", self.targets, self.cancel), [])
            send.assert_not_called()

    def test_only_exact_loaded_models_and_safe_ids(self):
        names = ["qwen", "x:cloud", "dup", "dup", "a\n", "$(id)", "<img>", "a\r", "../x", "z" * 130]
        with patch("plugin_ai.local_http", return_value=(200, {"models": [{"name": n} for n in names]})) as send:
            self.assertEqual([x.model for x in replay.loaded("ollama", self.cancel)], ["qwen"])
            self.assertTrue(send.call_args.kwargs["own_only"])
        with patch("plugin_ai.local_http", return_value=(200, {"data": [{"id": "red", "state": "loading"}]})):
            self.assertEqual(replay.loaded("lmstudio", self.cancel), [])

    def test_companions_are_fixed(self):
        with patch("subprocess.Popen") as start:
            for key in ("../bin", "x\n", "$(cmd)", "maprisma-playground --run"):
                self.assertFalse(replay.launch(key))
            start.assert_not_called()
            for key, (_title, args) in replay.COMPANIONS.items():
                with patch.object(replay, "program", return_value=Path("/usr/bin") / key):
                    self.assertTrue(replay.launch(key))
                    self.assertEqual(start.call_args.args[0], ["/usr/bin/" + key, *args])


class MapTest(unittest.TestCase):
    def test_synthetic_drag_without_a_surface_event_uses_offsets(self):
        gesture, axis = Mock(), Mock()
        gesture.get_current_event.return_value = None
        self.assertFalse(map_view.gesture_position(gesture)[0])
        view = SimpleNamespace(pan={axis: 200}, scroll_adjustment=axis, set_cursor_from_name=Mock())
        map_view.MapView.on_link_update(view, gesture, 0, 50)
        axis.set_value.assert_called_once_with(150)

    def test_fit_tall_and_steps(self):
        view = SimpleNamespace(viewport_width=lambda: 400, min_width=1200, scroll_adjustment=Mock(),
                               needed_height=lambda: 3200, axes={}, pending_center={}, relayout=Mock(), zoom=1,
                               on_zoom=None)
        view.scroll_adjustment.get_page_size.return_value = 480
        view.set_zoom = map_view.MapView.set_zoom.__get__(view)
        map_view.MapView.fit_width(view)
        self.assertEqual(view.zoom, 0.15)
        self.assertEqual(map_view.MapView.zoom_step(view, 1), 0.3)
        view.set_zoom(3)
        self.assertEqual(view.zoom, 2)

    def test_bounded_crop(self):
        for w, h in ((3200, 2732), (3200, 2734), (3200, 2800), (3840, 2160), (4096, 2304)):
            self.assertEqual(map_view.crop_pixels(w / 2, h / 2, 2), (w, h))
        for w, h in ((4608, 3072), (130000, 25), (1024, 80000)):
            a, b = map_view.crop_pixels(w, h, 2)
            self.assertLessEqual(max(a, b), 8192)
            self.assertLessEqual(a * b * 4, 36 * 1024 ** 2)

    def test_wheel_and_saved_look(self):
        view = SimpleNamespace(zoom_step=Mock(return_value=1.25), set_zoom=Mock(), on_zoom=None)
        map_view.MapView.load_options(view, {})
        self.assertTrue(view.hover_icons and view.three_d_cards and view.three_d_group_cards)
        self.assertEqual(view.hover_color, "#bdbdbd")
        for ctrl in (False, True):
            control = Mock()
            control.get_current_event_state.return_value = Gdk.ModifierType.CONTROL_MASK if ctrl else 0
            for wheel in (False, True):
                view.wheel_zoom = wheel
                self.assertEqual(map_view.MapView.on_scroll(view, control, 0, 1), ctrl != wheel)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "settings.json")
            for color in ("theme:window", "#00abff"):
                look = dict(three_d=False, three_d_cards=False, three_d_group_cards=True, hover_icons=False,
                            hover_color=color, wheel_zoom=True, line_colors={"model": "#112233"})
                ai_core.update_settings(path, flutter_map_layout=look)
                self.assertEqual(ai_core.setting("flutter_map_layout", path), look)
            for bad in ("#ff", "#112233\n", "#AABBCC", "theme:unknown", False, 7, None):
                self.assertFalse(flutter_map_editor.valid_layout({"hover_color": bad}))
            for key in ("wheel_zoom", "hover_icons", "three_d_cards", "three_d_group_cards"):
                self.assertFalse(flutter_map_editor.valid_layout({key: 1}))

    def test_exact_catalog(self):
        entry = mcp_ctl.normal({"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem@2.6.0"]})
        self.assertEqual(mcp_catalog.documented_pick(entry).key, "filesystem")
        for args in (["other", "@modelcontextprotocol/server-filesystem"], ["@modelcontextprotocol/server-filesystem-x"]):
            self.assertIsNone(mcp_catalog.documented_pick(dict(entry, args=args)))
        self.assertEqual(mcp_catalog.documented_pick(mcp_ctl.normal({"url": "https://mcp.context7.com/mcp"})).key,
                         "context7")
        self.assertIsNone(mcp_catalog.documented_pick(mcp_ctl.normal({"url": "https://mcp.context7.com/mcp?other"})))

    def test_manual_selection_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings_pages, "__file__", str(Path(tmp, "app.py"))):
            assets = Path(tmp, "assets")
            assets.mkdir()
            english = assets / "user-manual.pdf"
            english.touch()
            for lang in i18n.CODES - {"en"}:
                with patch.object(i18n, "current", return_value=lang):
                    self.assertEqual(settings_pages.SettingsPages.manual_path(), english)
                    expected = assets / f"user-manual.{lang}.pdf"
                    expected.touch()
                    self.assertEqual(settings_pages.SettingsPages.manual_path(), expected)

    def test_instruction_links_and_fifo(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("linked", "pipe"):
                folder = Path(tmp, name)
                folder.mkdir()
                file = folder / "SKILL.md"
                if name == "linked":
                    file.symlink_to(Path(tmp, "unrelated"))
                else:
                    os.mkfifo(file)
            group = inventory.SkillSet(tmp, ["linked", "pipe"])
            self.assertEqual(skills_ctl.member_metadata(group), ([], True))
