"""A real GTK build of the whole window (run by test_tab_links.MapPageNarrowTest under a headless Broadway
display with an isolated HOME, nothing scanned or started): the AI Map page at 917, 800, 600, 500 and 420 px and
wide again. The page is never wider than the window; the row above the map overflows into its own sideways
scroll in a narrow window (not at 1000 px), the rightmost chip comes into view by scrolling and by the
keyboard, what is selected stays readable (never "…"), the zoom, pin and Default layout stay inside; the
first connection's card is shown and its steps stack below 700 px; its animation (Watch how) does not widen
the page. Prints MAP OK."""

import sys
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import gi  # noqa: E402
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

import ai_popup  # noqa: E402

SELECTION = "Selected: Claude Code, Codex, Pi"


def spin(seconds):
    context = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        while context.pending():
            context.iteration(False)
        time.sleep(0.01)


def wait_for(predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        spin(0.1)
    assert predicate()


def inside(widget, ancestor, room, label):
    ok, bounds = widget.compute_bounds(ancestor)
    assert ok and widget.get_mapped(), (label, "not shown")
    assert bounds.get_x() >= -0.5 and bounds.get_x() + bounds.get_width() <= room + 0.5, \
        (label, round(bounds.get_x()), round(bounds.get_width()), room)


def visible_children(box):
    child = box.get_first_child()
    while child is not None:
        if child.get_visible():
            yield child
        child = child.get_next_sibling()


def page_fits(app, width, label):
    """The page is not wider than the window: nothing of it is cut off by the window's edge."""
    room = app.window.get_width()
    assert app.card.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= room, \
        (label, "the page needs", app.card.measure(Gtk.Orientation.HORIZONTAL, -1)[0], "of", room)
    for child in visible_children(app.stack.get_child_by_name("main")):
        inside(child, app.window, room, f"{label}: {type(child).__name__} on the page")


def resize(app, width):
    app.window.set_default_size(width, 800)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and (app.window.get_width() != width or app.card.get_width() > width):
        spin(0.1)
    spin(0.8)
    assert app.window.get_width() == width, ("not resized", width, app.window.get_width())


def chip_row(app):
    return app.map_bar_scroller.get_hadjustment()


def select(app, on):
    """An active selection (its label and Clear selection), as update_selection_labels shows it, or none."""
    app.side_filter.set_label(SELECTION if on else "")
    app.map_show_all.set_visible(on)
    deadline = time.monotonic() + 5
    spin(0.3)
    natural = app.side_filter.measure(Gtk.Orientation.HORIZONTAL, -1)[1]
    while on and time.monotonic() < deadline and app.side_filter.get_width() < natural - 0.5:
        spin(0.1)                            # laid out anew (Broadway's frames come when they come)
    spin(0.3)


def check(app, width, selected):
    resize(app, width)
    select(app, selected)
    room = app.window.get_width()
    page_fits(app, width, f"{width}")
    # The zoom, the pin and Default layout (the rightmost control) stay in view.
    for widget, name in ((app.zoom_label, "zoom"), (app.layout_pin, "pin"), (app.map_layout_reset, "Default layout")):
        inside(widget, app.window, room, f"{width}: {name}")
    inside(app.map_scroller, app.window, room, f"{width}: the map's view")
    # The row above the map: scrolls in a narrow window, fits without scrolling in a wide one.
    row = chip_row(app)
    overflows = row.get_upper() > row.get_page_size() + 0.5
    # A hovering overlay scrollbar used to take clicks from the Agents button in half-screen tiles.
    scroller = app.map_bar_scroller
    scrollbar = scroller.get_parent().get_child_at(0, 1)
    wait_for(lambda: scrollbar.get_mapped() == overflows)
    if overflows:
        assert scrollbar.get_adjustment() == row
        wait_for(lambda: scrollbar.get_height() > 0)
        ok, track = scrollbar.compute_bounds(scroller)
        assert ok and track.get_height() > 0 and track.get_y() >= scroller.get_height(), \
            (width, "scrollbar overlaps buttons", track.get_y(), track.get_height(), scroller.get_height())
    if not selected and width >= 1000:
        assert not overflows, (width, "a wide window needs no scrolling", row.get_upper(), row.get_page_size())
    if width <= 500:
        assert overflows, (width, "the row should scroll here", row.get_upper(), row.get_page_size())
    # What is selected reads in full (scrolls, never "…").
    assert not app.side_filter.get_layout().is_ellipsized(), (width, "selection ellipsized",
                                                              app.side_filter.get_width())
    # The rightmost chip (Models): by scrolling, and by the keyboard.
    models = list(app.layer_buttons.values())[-1] if isinstance(getattr(app, "layer_buttons", None), dict) \
        else None
    if overflows:
        row.set_value(0)
        spin(0.2)
        # The keyboard: Tab brings a chip into view (the viewport scrolls to the focused child; Broadway's
        # focus handling is not reliable enough to press Tab here, the property that does it is checked).
        assert app.map_bar_scroller.get_child().get_scroll_to_focus(), "the chips must scroll to the keyboard"
        row.set_value(row.get_upper() - row.get_page_size())
        deadline = time.monotonic() + 4
        while models is not None and time.monotonic() < deadline:
            spin(0.1)                            # laid out at the new scroll position
            ok, bounds = models.compute_bounds(app.map_bar_scroller)
            if ok and bounds.get_x() + bounds.get_width() <= app.map_bar_scroller.get_width() + 0.5:
                break
        if models is not None:
            inside(models, app.map_bar_scroller, app.map_bar_scroller.get_width(), f"{width}: Models scrolled")
    # The first connection's card: shown, its steps stacked below 700 px, inside the window.
    first = app.first_steps_row
    inside(first, app.window, room, f"{width}: the first connection's steps")
    assert (first.get_orientation() == Gtk.Orientation.VERTICAL) == (width < app.MAP_NARROW), width
    print(f"{width}{' selected' if selected else ''}: page {app.card.get_width()} px, row {round(row.get_upper())} in {round(row.get_page_size())} px",
          flush=True)


# A desktop that sizes the window itself (as on Hyprland, or a user's resize): the window keeps the width given.
ai_popup.desktop.header_moves_window = lambda: True
app = ai_popup.AgentsMap()
# Its own instance even while AI Agents Map runs on this desktop: the test keeps the real session bus,
# and as a remote instance of the running app GTK never starts it up (adding a window then crashes).
app.set_flags(app.get_flags() | Gio.ApplicationFlags.NON_UNIQUE)
app.register(None)
assert not app.get_is_remote()
app.make_window()
app.build_window()
app.collect = lambda: None              # nothing of this PC is looked at
app.window.present()
spin(1.0)
app.first_card.set_visible(True)         # the first connection's card shown
spin(0.5)
# A resize can change the adjustment repeatedly before GTK returns to the main loop.
for _ in range(2):
    with patch.object(GLib, "idle_add", wraps=GLib.idle_add) as schedule:
        for _ in range(32):
            chip_row(app).emit("changed")
        assert schedule.call_count == 1, ("toolbar callbacks per resize burst", schedule.call_count)
    spin(0.2)

for width in (917, 800, 600, 500, 420, 1000):    # Broadway's screen is 1024 px wide
    for selected in (False, True):
        check(app, width, selected)
# Watch how at 420 px: the 560 px animation scrolls sideways inside the card, the page stays the window's width.
resize(app, 420)


def buttons(widget):
    found, stack = [], [widget]
    while stack:
        item = stack.pop()
        if isinstance(item, Gtk.Button):
            found.append(item)
        child = item.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    return found


def texts(widget):
    found, stack = [], [widget]
    while stack:
        item = stack.pop()
        if isinstance(item, Gtk.Label):
            found.append(item.get_label())
        child = item.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    return found


watch = next(b for b in buttons(app.first_card) if "Watch how" in texts(b))
watch.emit("clicked")
spin(1.5)
page_fits(app, 420, "420 with Watch how")
inside(app.first_steps_row, app.window, 420, "420 with Watch how: the steps")
app.first_sketch.stop() if hasattr(app.first_sketch, "stop") else None
print("MAP OK")

# The hidden search field must never eat Backspace. Run through the actual capture handler.
from gi.repository import Gdk
resize(app, 600)
app.show_page("main")
app.header_more_items["discover"].emit("clicked")
discover = app.discover
for query in ("invoices", "Rechnungen"):
    discover.query.set_text(query)
    spin(0.2)
    assert [item.title for item in discover.items] == ["Filesystem"]
    for key in (Gdk.KEY_BackSpace, Gdk.KEY_Escape):
        discover.rows.get_first_child().emit("clicked")
        spin(0.2)
        assert not discover.left.get_visible()
        assert app.on_key(None, key, 0, 0)
        assert discover.left.get_visible() and discover.selection is None
        assert discover.query.get_text() == query and len(discover.items) == 1
assert app.on_key(None, Gdk.KEY_Escape, 0, 0)
assert app.page_name() == "main"
print("DISCOVER OK")

# Exercise the narrow single-pane guide. Nothing in the practice flow may call a real action.
import discover as catalog
resize(app, 420)
discover.open()
with patch.object(catalog, "available_ram", return_value=None), \
        patch("netfetch.fetch", side_effect=AssertionError("network")) as network, \
        patch("connect.apply", side_effect=AssertionError("write")) as apply:
    app.guide_vram = None
    discover.query.set_text("Review commits")
    discover.guide()
    spin(0.25)
    assert "RAM Unknown (Available) · VRAM Unknown" in texts(discover.details)
    assert not discover.left.get_visible()
    for caption in ("Preview", "Connect", "Undo", "Discover · Git"):
        next(b for b in buttons(discover.details) if caption in texts(b)).emit("clicked")
        spin(0.1)
    assert app.on_key(None, Gdk.KEY_Escape, 0, 0)
    spin(0.2)
    assert discover.query.get_text() == "Review commits"
    assert app.window.get_focus().is_ancestor(discover.query)
    network.assert_not_called()
    apply.assert_not_called()
print("GUIDE OK")

# Open through the actual shortcut. A cancelled review cannot start a login or save a key.
import agents
import agent_details
from gi.repository import Adw
app.show_page("main")
app.agent_list = [agents.Agent("codex", "Codex", "", installed=True)]
app.agent_infos = {"codex": agent_details.Details(plan="Sample plan", today_prompts=5)}
app.running = {"codex": ["example"]}
app.working_agents = {"codex"}
app.tab_decided = True
app.map_stale = False
app.set_main_tab("map")
with patch.object(app, "run_sign_in") as login, patch.object(app, "ask_key") as key_entry:
    assert app.on_key(None, Gdk.KEY_L, 0, Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK)
    spin(0.6)
    live = app.window.get_visible_dialog()
    assert live and live.get_title() == "Live agents"
    assert "Terminal" in texts(live)
    assert any("Sample plan" in text and "5 prompts" in text for text in texts(live))
    next(b for b in buttons(live) if "Sign in…" in texts(b)).emit("clicked")
    spin(0.8)
    review = app.window.get_visible_dialog()
    assert isinstance(review, Adw.AlertDialog)
    review.close()
    spin(0.5)
    login.assert_not_called()
    key_entry.assert_not_called()
    if app.window.get_visible_dialog() == live:
        live.close()
        spin(0.5)
print("LIVE OK")

# Use a tall, inert graph so that both axes overflow at every tested scale.
import graph
view = app.side_map
app.first_card.set_visible(False)
fixture = graph.Graph()
for i in range(18):
    fixture.add(graph.Node(f"mcp:test{i}", 0, f"Test {i}", kind="mcp"))
fixture.add(graph.Node("agent:codex", 1, "Codex", kind="agent"))
fixture.add(graph.Node("runtime:local", 2, "Local", kind="runtime"))
fixture.link("agent:codex", "mcp:test9", "mcp")
view.set_graph(fixture, [])
view.set_layers(set(graph.LAYERS))
row, sort = view.header_controls.rows[0]
h = app.map_scroller.get_hadjustment()
v = app.map_scroller.get_vadjustment()
wait_for(lambda: view.zoom < 1 and not view.fit_pending and h.get_upper() <= h.get_page_size()
         and v.get_upper() <= v.get_page_size() and not view.header_controls.pending)
view.set_zoom(1.0)
wait_for(lambda: h.get_upper() > h.get_page_size() and not view.pending_center)
h.set_value(0)
v.set_value(0)
wait_for(row.get_mapped)
spin(0.3)
sort.grab_focus()
sort.popup()
spin(0.3)
next(b for b in buttons(sort.get_popover()) if any("Installed & connected first" in s for s in texts(b))).emit("clicked")
spin(0.5)
assert app.page_name() == "main" and view.priority_columns == {0}
assert view.groups(0)[0][0].id == "mcp:test9"
assert view.order["mcp"][0] == "mcp:test0"
sort.popup()
spin(0.3)
next(b for b in buttons(sort.get_popover()) if any("340 px" in s for s in texts(b))).emit("clicked")
wait_for(lambda: view.boxes["mcp:test0"][2] == 340)
app.load_map_layout()
assert view.column_widths == {0: 340} and view.priority_columns == {0}
view.set_zoom(1.5)
wait_for(lambda: not view.pending_center)
h.set_value(120)
v.set_value(300)


def center():
    return [(a.get_value() + a.get_page_size() / 2) / view.zoom for a in (h, v)]


point = center()
for zoom in (1.75, 2.0, 1.5):
    view.set_zoom(zoom)
    wait_for(lambda: not view.pending_center)
    assert all(abs(a - b) <= 1 for a, b in zip(point, center())), (point, center())
assert app.on_key(None, Gdk.KEY_0, 0, Gdk.ModifierType.CONTROL_MASK)
wait_for(lambda: h.get_upper() <= h.get_page_size() + 1 and v.get_value() == 0)
print("COLUMNS OK")
