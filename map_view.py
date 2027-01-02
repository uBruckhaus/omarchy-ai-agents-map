"""The Map: graph.Graph drawn as four columns of boxes joined by curves.

Hovering a box lights it and everything it is joined to; the rest fades.
A click selects a box (agent, provider, anything), Shift+click adds or
removes more; only one agent at a time (another agent replaces it). With
an agent selected, a click on a model of a local LLM the agent is
connected to calls on_pick_model(agent id, runtime id, model) to make it
the agent's model. In a category with a selection (agents, say) only the
selected boxes stay; the other columns keep every box, but only the
connections of the selection are drawn and the rest fades. Holding Shift
brings the hidden boxes back (faded) so more can be added.

Dragging from an agent to a local LLM, an MCP server or a skill set (or back) draws a
line; letting go over a fitting box calls on_link(agent id, target id) to
set it up. Clicking an agent's line to a local LLM or MCP server selects
it (a hook at the far end); dragging it to another LLM calls
on_relink(agent, old, new), onto empty space on_relink(agent, old, None).
A local LLM's line to a model that agents use (drawn in the accent colour) can be
selected the same way: dragging its end onto another model of that local LLM calls
on_remodel(runtime, old model, new model), onto empty space on_remodel(runtime, old, None).
Drawing from a local LLM or an online provider to one of its models calls on_attach(provider,
model): agents are given that model (the window asks which). Drawing from an agent to a model of a
provider it is connected to (or from the model to the agent) calls on_pick_model, as a click does.
Selecting a box shows a hook (orange: the theme's signal colour, apart from the lines' own) on
every line of it that can be moved or removed, so what can be done is in view; a hook is grabbed
at once, without clicking its line first, and hovering it says what dragging it does.
Right-click on a box calls on_context(node id, box rectangle).
The pin at a box's top right corner (shown on hover, filled when pinned)
keeps that box's connections lit: while anything is pinned, hovering other
boxes changes nothing.
Dragging a model box onto another model folder (a group in the models column)
calls on_move(model id, folder, rectangle) when move_target_ok(model id, folder) agrees.
Zoom (set_zoom, Ctrl+scroll): the drawing is scaled; boxes, lines and
clicks stay in map units (x / zoom), rectangles handed out are in pixels.
Each agent's active path (agent → provider in use → its model) is drawn
bold in the accent colour: every agent's without a selection, else only
the selected or hovered agent's.
Colours come from the Omarchy theme (set_palette).
"""

import math
import time

import cairo

import graph as graph_model
import map_3d
import usage_box
from glyphs import MCP_GLYPHS, glyph
from i18n import _

import gi

gi.require_version("PangoCairo", "1.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Gdk, GLib, Graphene, Gtk, Pango, PangoCairo  # noqa: E402

import icons  # noqa: E402
import map_columns

NODE_H = 66             # Maprisma's box: a top row, the detail, the controls
NODE_GAP = 8
GROUP_GAP = 18           # between two cards of a column
CARD_HEAD = 26           # a card's header: its title, a count, the grip to move the card
CARD_PAD = 8             # room around the boxes inside a card
GROUP_LABEL_H = CARD_HEAD + 2   # from a card's top to its first box
ADD_H = 34               # a card's + card (Add MCP server, Add skills, Add model)
SUMMARY_TOP = 6          # the columns' summary cards (Maprisma's MapGroupCard): their top,
SUMMARY_H = 48           # their height
HEADER_H = SUMMARY_TOP + SUMMARY_H + 14   # room above the cards: the summaries
ORDER_KEEP = 300         # ids a group's saved order keeps (also of boxes gone for now, so they come back in place)
PAD = 12
ZOOM_STEPS = (0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0)
COLUMN_GAP_MIN = 56
COLUMN_GAP_MAX = 300
AGENT_LINK_ROOM = 48     # left of the agents' card when it is the first column: their arrows
NODE_W_MAX = 260
NODE_W_MIN = 120
PIN_W = 14               # the pin's square at a box's top right
HOOK_R = 8               # a hook's radius: the grip at a movable line's end
PIN, PIN_OUTLINE = "\U000F0403", "\U000F0931"   # Nerd Font pin, pin-outline
PLAY, CONSOLE = "\U000F040A", "\U000F018D"      # Nerd Font play, console: an agent's start button
STOP_VRAM = 256 * 1024 ** 2                        # a local LLM holding this much GPU memory gets a stop button
STOP = "\U000F04DB"                              # Nerd Font stop: beside the console while it runs here
ANIMATION_MODES = ("all", "agents", "off")    # Settings › Map animations
START_W = 18             # the start button's square, left of where the pin and the tick go
# An agent box's symbols sit in a strip of their own at its right (no background, no frame), each
# in a fixed slot, so they line up from box to box and never cover the name. From the right, just
# inside the pin's corner (STRIP_RIGHT): start/stop, the stop for instances outside this window,
# the battery or today's cost, the console, subagents, traffic. The strip is as wide as all of them
# together, also while some are not shown; the box (and its column) grows to fit the name. A
# selected agent's tick goes left of the strip (CHECK_ROOM, taken from the name only then).
CHECK_ROOM = 24          # the tick of a selected box (left of the pin, or of an agent's strip)
STRIP_RIGHT = PIN_W + 4  # from an agent box's right edge to its strip: the pin's corner only
BUTTON_SLOT = START_W + 4
MARK_SLOT = 23           # the subagents mark and the traffic arrows (14 px and their margins)
BATTERY_SLOT = 29        # the battery (20 px, its nub and margins); a cost label may need more
TILE_ROOM = 44           # from a box's left to its text: the icon tile (draw_tile)
TEXT_W_MAX = 220         # an agent's name or detail wider than this is shortened (…)
TEXT_GAP = 6             # between an agent's text and its symbols
# The categories whose boxes each column holds (a column with none of them on is gone).
# Categories: selecting in one hides that category's other boxes.
CATEGORY = {"agent": "agent", "cloud": "provider", "runtime": "provider", "model": "model", "more": "model",
            "mcp": "tool", "skills": "tool"}
# The icon tile at a box's start: its glyph and the colour of the kind's lines.
TILE_GLYPHS = {"cloud": "cloud", "runtime": "chip", "model": "model", "more": "folder", "skills": "skill",
               "mcp": "app", "agent": "robot", "subagent": "steps"}
TILE_TONES = {"mcp": "yellow", "skills": "green", "model": "muted", "more": "muted"}
# "available": set up but not in use (dotted), in the alert colour of the header's ! (the legend too).
# "loaded": a provider → model line while that model is loaded but no agent uses it (solid, light).
EDGE_COLORS = {"uses": "accent", "available": "red", "offer": "muted", "serves": "muted", "mcp": "yellow", "skills": "green",
               "loaded": "fg", "models": "magenta",   # models: agents on different models of one local LLM
               "subagent": "accent"}                  # subagent: an agent → a subagent it works with


def rgba(hex_code: str, alpha: float = 1.0):
    color = Gdk.RGBA()
    if not color.parse(hex_code or "#888888"):
        color.parse("#888888")
    return color.red, color.green, color.blue, alpha


ICON_RECTS = ("menu_rects", "pin_rects", "details_rects", "setup_rects", "start_rects", "console_rects",
              "stop_rects", "halt_rects", "subagent_rects", "traffic_rects")


def gesture_position(gesture):
    event = gesture.get_current_event()
    return event.get_position() if event is not None else (False, 0.0, 0.0)


def inside_rect(rect, x, y):
    left, top, width, height = rect
    return left <= x < left + width and top <= y < top + height


def icon_background(view, cr, name, node_id):
    if getattr(view, "hot_icon", None) != (name, node_id) or not view.hover_icons:
        return
    x, y, w, h = getattr(view, name)[node_id]
    tone = "accent" if view.hover_color == "theme:window" else view.hover_color
    cr.save()
    cr.new_path()
    cr.set_source_rgba(*view.color(tone))
    cr.arc(x + w / 2, y + h / 2, 10, 0, 2 * math.pi)
    cr.fill()
    cr.restore()


def crop_pixels(width, height, scale):
    """Native through 4096 × 2304. Bound a single RGBA texture to 36 MiB."""
    factor = min(scale, 8192 / max(width, height), math.sqrt(9437184 / (width * height)))
    return max(1, int(width * factor)), max(1, int(height * factor))


class MapView(Gtk.DrawingArea):
    three_d_cards = three_d_group_cards = hover_icons = True
    wheel_zoom = False
    hover_color = "#bdbdbd"
    hot_icon = None
    pan = None

    def load_options(self, look):
        for key in ("three_d_cards", "three_d_group_cards", "hover_icons", "wheel_zoom", "hover_color"):
            setattr(self, key, look.get(key, getattr(MapView, key)))

    def apply_look(self, look):
        self.load_options(look)
        self.set_three_d(map_3d.enabled(look))
        self.queue_draw()

    def __init__(self):
        super().__init__()
        self.graph = None
        self.tints = {}          # edge index -> colour name (model_tints)
        self.headers = ["", "", "", ""]
        self.colors = {}
        self.radius = 6
        self.boxes = {}          # node id -> (x, y, w, h)
        self.hover = None
        self.defaults = set()    # model ids some agent uses by default
        self.group_titles = {}   # group key or node kind -> its card's title (translated by the window)
        self.group_labels = []   # (key, (x, y, w, h) of the card, title, detail, count, kind) drawn this time
        # Each column's summary card on top (Maprisma): its title, "n on · m more available", Expand.
        self.summaries = {}      # column -> (x, y, w, h)
        self.column_titles = {0: "MCP servers and skills", 1: "Agents", 2: "Providers", 3: "Models"}
        self.summary_counts = None   # summary_counts(column) -> (more available, found on this PC)
        self.summary_texts = ("{0} on · {1} more available", "{0} found on this PC · Expand",
                              "None yet · Expand to add one", "Expand")
        self.on_expand = None    # on_expand(column): the column's own page
        # Each column's state (Maprisma: green ✓, yellow tips and updates, red ! something to fix), left of
        # its title; on_status(column) opens its list.
        self.column_status = {}  # column -> "ok" | "hint" | "warn"
        self.status_rects = {}
        self.on_status = None
        self.on_add = None       # on_add(kind, target): a card's + card ("mcp", "skills", "model" + runtime key)
        self.add_rects = {}      # card key -> [((x, y, w, h), (kind, target)), ...]
        self.add_model_runtimes = None  # optional set of runtime keys that support adding models
        # Programs switched on but not installed: card key -> [(kind, command, name, add-on id)], shown
        # as dashed rows with a menu (Install…, Add-on…, Switch off); on_missing(item, rect) opens it.
        self.missing = {}
        self.missing_rects = {}
        self.on_missing = None
        self.missing_text = "Not installed"
        self.add_texts = {"mcp": ("Add MCP server", "Recommended, registry, this PC"),
                          "skills": ("Add skills", "This PC or the web"), "model": ("Add model", "Download for {0}")}
        self.order = {}          # group key -> box ids in the user's order (saved; new boxes go last)
        self.cards = {}          # group key -> [x, y] where the user put its card (map units; saved)
        self.card_rects = {}     # group key -> (x, y, w, h) of its card as drawn
        self.collapsed = set()   # group keys whose card shows only its header (saved; open by default)
        self.folded = set()      # box ids in a collapsed card: their lines end at its header, not drawn
        self.on_layout = None    # callback() after the order or a card's place changed (the window saves it)
        self.card_tip = "Click to fold or open this card. Drag to move it. Drag a box inside its card to change the order"
        self.active = {}         # agent id -> edge indexes of its active path (provider in use, its model)
        self.selected = []       # node ids picked by clicking, in click order
        self.on_selection = None # callback(list of selected nodes)
        self.on_link = None      # callback(agent node id, runtime node id) after a drawn line
        self.offer_tip = ""      # tooltip of an "offer" line ("{0}" agent, "{1}" provider)
        self.link = None         # while drawing: {"from": id, "x": .., "y": .., "target": id or None}
        self.on_relink = None    # callback(agent id, old runtime id, new runtime id)
        self.on_remodel = None   # callback(runtime id, old model id, new model id or None): a model line moved
        self.on_attach = None    # callback(runtime id, model id): a line drawn from a local LLM to its model
        # What a line can do, on hover (translated by the window): an agent's line, a model line
        # ({0}: the agents that use the model).
        self.edge_tips = ("Drag its orange hook to another local LLM, or onto empty space to remove it",
                          "Used by {0}. Drag its orange hook onto another model (they switch to it) "
                          "or onto empty space (they are disconnected)",
                          "Used by {0}, in use right now",
                          "Loaded, no agent uses it. Drag its orange hook into empty space to unload "
                          "it, or onto another model to load that one instead",
                          "Used by {0}. Drag its orange hook onto another model: they switch to it",
                          "Drag its orange hook into empty space to sign out",
                          "Not working: click the line to see why, then repair or remove it")
        self.pick_tip = "Click: {0} uses this model"   # a model the selected agent can switch to
        self.on_context = None   # callback(node id, (x, y, w, h)) for a right-click
        self.on_pick_model = None  # callback(agent id, runtime id, model name): a model clicked
        self.selected_edge = None  # (agent id, runtime id) of the clicked line
        self.pinned = []         # node ids whose connections stay lit, whatever the pointer is over
        self.pin_rects = {}      # node id -> rectangle of its pin, for clicks
        self.pin_tips = ("Pin", "Unpin")   # tooltips (pin, unpin), translated by the window
        self.start_rects = {}    # agent box id -> rectangle of its start button, for clicks
        self.stop_rects = {}     # agent box id -> rectangle of its stop button (while it runs here)
        self.console_rects = {}  # agent box id -> its console while it runs (here or in a window of its own)
        self.on_console = None   # on_console(node id, its rectangle): its terminals (here, windows, background)
        self.batteries = {}      # box id -> (left 0..1, colour, tooltip): an online agent's limits, a local LLM's GPU
        self.costs = {}          # agent box id -> (label, tooltip, colour): paid per token, today's cost, no battery
        self.cost_rects = {}     # agent box id -> rectangle of that label (its tooltip)
        self.menu_rects = {}     # box id -> rectangle of its ⋮ (its menu, as a right-click)
        self.line_colors = {}    # Settings › Map: line kind -> "#rrggbb" or "theme:<name>" (Maprisma's)
        self.used_only = set()   # cards whose filter shows only the connected or pinned boxes
        self.filter_rects = {}   # card key -> rectangle of its filter symbol
        self.details_rects = {}  # box id -> rectangle of its ⓘ (its details)
        self.has_details = None  # has_details(node id) -> bool: a box with a details page gets ⓘ
        self.on_details = None   # on_details(node id): open it
        self.updates = {}        # box id -> newer version: the ↑ badge (set_updates)
        self.update_rects = {}   # box id -> rectangle of that badge (its tooltip)
        self.battery_rects = {}  # agent box id -> rectangle of its battery, for the tooltip
        self.traffic = {}        # agent box id -> (in B/s, out B/s, moving): a running agent's ⇅
        self.traffic_rects = {}  # agent box id -> rectangle of its ⇅ (click: its network page)
        self.on_traffic = None   # callback(agent box id): the ⇅ clicked
        self.traffic_tip = None  # callback(agent box id) -> tooltip of the ⇅
        self.subagents = {}      # agent box id -> (subagents working now, listed): its subagents mark
        self.subagent_rects = {} # agent box id -> rectangle of that mark (click: the subagents page)
        self.on_subagents = None # callback(agent box id): the mark clicked
        self.subagents_tip = None  # callback(agent box id) -> tooltip of the mark
        self.agent_links = set() # (agent box id, agent box id): the first started the second and uses it
        self.agent_link_tip = None   # callback(user box id, used box id) -> tooltip of that line
        self.agent_link_points = []  # [(user, used, [(x, y)…])] of the lines drawn (for the tooltip)
        self.start_state = None  # start_state(node id) -> "start", "show" (runs here) or "" (no button)
        self.on_start = None     # on_start(node id): start it, or show its terminal
        self.on_stop = None      # on_stop(node id): stop it (it runs here)
        self.outside_count = None    # outside_count(node id) -> instances running outside this window
        self.on_halt = None      # on_halt(node id, its rectangle): which of those to stop (a menu)
        self.halt_tip = "Stop an instance…"   # translated by the window
        self.halt_rects = {}     # agent box id -> its stop button for instances outside this window
        self.start_tips = ("Start", "Show terminal")   # translated by the window
        self.group_rects = {}    # model folder -> rectangle of its group in the models column
        self.move_target_ok = None  # callback(model id, folder) -> bool: may the model go there
        self.on_move = None      # callback(model id, folder, (x, y, w, h)): a model dropped on a folder
        self.on_failed_edge = None # callback((agent id, target id), (x, y, w, h)): a line with hints clicked
        self.marker_points = []    # ((source, target), x, y) of the "!" on failed lines, for clicks
        self.marker_holes = {}     # 3D: (source, target) -> the shapes hiding parts of its "!" (draw_3d)
        self.block_depths = {}     # 3D: box id or ("summary", column) -> its walls' depth as last drawn
        self.shift = False       # Shift held: hidden boxes come back to be added
        self.layers = set(graph_model.LAYERS)   # categories switched on
        self.mode_off = set()    # categories the header's setup choice (All · Online · Local LLMs) leaves out
        self.mode_hidden = set() # boxes it leaves out (agents that cannot use local LLMs)
        self.column_x = {}       # column -> x of its boxes, for the headings
        self.priority_columns = set()
        self.connected_ids = set()
        self.column_widths = {}
        self.header_controls = None
        self.axes = {}
        self.pending_center = {}
        self.fit_pending = False
        self.min_width = 0       # the least width the columns need side by side (layout)
        self.view_columns = 0    # >0: the view's width is shared by this many columns, more scroll sideways
        self.text_widths = {}    # (text, font) -> pixels (text_width)
        self.measure = None      # the Pango layout text_width measures with
        self.zoom = 1.0          # drawing scale (ZOOM_STEPS)
        self.on_zoom = None      # callback(zoom) after Ctrl+scroll
        self.usage = None        # gpu_usage.Usage: GPU memory per local LLM, loaded models, activity
        self.activity_paused = False
        self.animate = "all"     # Settings › Map animations: "all" (agents and other apps), "agents", "off"
        self.flow_layer = None   # FlowLayer over the map (with_flow_layer)
        self.working = None      # agent commands working now (agent_activity); None: every running one flows
        self.mcp_busy = set()    # (agent command, MCP server name) a working agent uses now (mcp_activity)
        self.ub = {}             # agent id -> usage_box.Reading: the usage statistics box on its flowing line
        self.usage_items = usage_box.ITEMS   # what the box shows (Settings › Usage statistics box)
        self.usage_size = usage_box.SIZES[0]  # its text size in pt
        self.outside = {}        # runtime id -> {model id: "in use · Video Trans"}: an app outside the map generates
        self.texture = None      # ((width, height, scale), Gdk.Texture): the map's last drawing
        self.three_d = True      # Settings › Map › 3D map layout (map_3d.py; Maprisma task 069b)
        self.used_in = {}        # agent command -> projects that use it: the "Used in N projects" badge (task 091)
        self.used_rects = {}     # agent box id -> rectangle of that badge
        self.on_used_in = None   # on_used_in(agent command): the Projects tab with its chip
        self.used_tip = lambda n: f"Used in {n} projects"   # translated by the window
        self.can_setup = None    # can_setup(node id) -> bool: a local LLM with Setup (Configure for this PC)
        self.on_setup = None     # on_setup(node id): its Setup page
        self.setup_rects = {}    # runtime box id -> rectangle of its speed symbol
        self.setup_tip = "Setup"
        self.focused = None      # the box Show on map / Fix on map marks (framed, pulsing)
        self.focus_began = 0.0
        self.pulse_id = 0
        self.sockets = []        # (x, y, rgba, card z) where the cables drawn this time meet their boxes (3D)
        self.stage = map_3d.Stage()   # the 3D floor, kept per size and palette
        self.pal_cache = (None, None)  # (self.colors, map_3d.Palette of them)
        self.scroll_adjustment = None
        self.connect("map", lambda *_: self.follow_scrolling())
        self.set_hexpand(True)
        self.set_vexpand(True)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self.on_motion)
        motion.connect("leave", lambda *_: self.set_hover(None))
        self.add_controller(motion)
        click = Gtk.GestureClick()
        click.connect("released", self.on_click)
        self.add_controller(click)
        context = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        context.connect("pressed", self.on_right_click)
        self.add_controller(context)
        drawer = Gtk.GestureDrag()
        drawer.connect("drag-begin", self.on_link_begin)
        drawer.connect("drag-update", self.on_link_update)
        drawer.connect("drag-end", self.on_link_end)
        self.add_controller(drawer)
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self.on_scroll)
        self.add_controller(scroll)

    def set_used_in(self, counts: dict):
        """{agent command: projects}: the agent boxes' "Used in N projects" badge."""
        counts = {k: v for k, v in counts.items() if type(v) is int and v > 0}
        if counts != self.used_in:
            self.used_in = counts
            self.queue_draw()

    def box_rect(self, node_id: str):
        """The box's rectangle on the map in pixels (as last laid out), None when it is not on it."""
        rect = self.boxes.get(node_id)
        if rect is None or node_id in self.folded:
            return None                        # not drawn: its card is folded
        return self.to_pixels(rect)

    def set_focused(self, node_id):
        """Show on map / Fix on map: the box framed in the accent colour, a brief ring pulsing around it."""
        if node_id == self.focused:
            return
        self.focused = node_id
        self.focus_began = time.monotonic()
        if node_id is None and self.pulse_id:
            GLib.source_remove(self.pulse_id)
            self.pulse_id = 0
        elif node_id is not None and not self.pulse_id and self.animations_allowed():
            self.pulse_id = GLib.timeout_add(60, self.pulse)
        self.queue_draw()

    def pulse(self):
        if (self.focused is None or self.get_root() is None or not self.get_mapped()
                or not self.animations_allowed() or (time.monotonic() - self.focus_began) >= 2.4):
            self.pulse_id = 0
            self.queue_draw()
            return False
        self.queue_draw()
        return True

    def set_three_d(self, on: bool):
        """Settings › Map › 3D map layout: raised cards and boxes, cables, a floor; off: the flat map."""
        on = bool(on)
        if on != self.three_d:
            self.three_d = on
            if not on:
                self.stage = map_3d.Stage()      # the floor's image is not kept while flat
                self.marker_holes = {}
            self.queue_draw()
            if self.flow_layer is not None:
                self.flow_layer.queue_draw()

    def palette_3d(self):
        """map_3d's colours of this palette, worked out once per palette (None: the flat map)."""
        if not self.three_d:
            return None
        colors, pal = getattr(self, "pal_cache", (None, None))
        if pal is None or colors is not self.colors:
            pal = map_3d.palette(self.color)
            self.pal_cache = (self.colors, pal)
        return pal

    def set_palette(self, colors: dict, radius: int):
        self.colors = dict(colors)
        self.radius = max(0, min(radius, 12))
        self.queue_draw()
        if self.flow_layer is not None:
            self.flow_layer.queue_draw()

    def set_batteries(self, batteries: dict):
        """{box id: (left, colour, tooltip)} from agent_details.battery or gpu_battery: drawn in the box."""
        if batteries != self.batteries:
            self.batteries = dict(batteries)
            self.queue_draw()

    def set_costs(self, costs: dict):
        """{agent box id: (label, tooltip, colour)}: an agent paid per token (no plan limits) shows today's
        cost where a battery would be, green, yellow or red against a day's limit (Settings › Costs)."""
        if costs != self.costs:
            self.costs = dict(costs)
            self.queue_draw()

    def cost_at(self, x, y):
        return next((n for n, (bx, by, bw, bh) in self.cost_rects.items()
                     if bx <= x <= bx + bw and by <= y <= by + bh and n in self.costs), None)

    def set_traffic(self, rates: dict):
        """{agent box id: (in, out, moving)} of the running agents (traffic_page.sample_traffic)."""
        if rates != self.traffic:
            self.traffic = dict(rates)
            self.queue_draw()

    def set_subagents(self, counts: dict):
        """{agent box id: (subagents working now, listed)} (subagents.py): the mark in those agents' boxes,
        lit while one works, dim while it only has finished ones listed."""
        counts = {k: (working, listed) for k, (working, listed) in counts.items() if working or listed}
        if counts != self.subagents:
            self.subagents = counts
            self.queue_draw()

    def set_agent_links(self, links):
        """{(user agent box id, used agent box id)} (subagents.agents_using_agents): an arrow between them."""
        links = set(links)
        if links != self.agent_links:
            self.agent_links = links
            self.queue_draw()

    def agent_link_at(self, x, y, reach: float = 6):
        return next(((user, used) for user, used, points in self.agent_link_points
                     if any(math.hypot(px - x, py - y) <= reach for px, py in points)), None)

    def drawn_agent_links(self) -> list:
        """[(user, used)] of the arrows between agents that are on the map now, in drawing order."""
        return [(u, v) for u, v in sorted(self.agent_links) if u in self.boxes and v in self.boxes
                and u not in self.folded and v not in self.folded]

    def called_agents(self) -> set:
        """The agents another one on the map uses now (the arrow's end): their lines in the collaboration colour."""
        return {used for _user, used in self.drawn_agent_links()}

    def collab_edges(self) -> set:
        """Edge indexes of the called agents' paths (agent → provider → model), drawn in the collaboration
        colour as long as the other agent uses it, also where another agent shares the provider's line."""
        return set().union(*(self.active.get(agent, set()) for agent in self.called_agents()))

    def agent_link_curve(self, user: str, used: str) -> tuple:
        """(start, control 1, control 2, end) of the arc from `user` to `used` along the left of their card;
        the end is where the arrowhead's base is. Several arcs: each a bit further out."""
        number = self.drawn_agent_links().index((user, used))
        ux, uy, _uw, uh = self.boxes[user]
        vx, vy, _vw, vh = self.boxes[used]
        start, end = (ux, uy + uh / 2 - 4), (vx - 7, vy + vh / 2 + 4)
        out = min(26 + 10 * number + min(40.0, abs(end[1] - start[1]) * 0.12), min(start[0], end[0]) - 4)
        return start, (start[0] - out, start[1]), (end[0] - out, end[1]), end

    @staticmethod
    def bezier(points, t: float) -> tuple:
        start, c1, c2, end = points
        return tuple((1 - t) ** 3 * a + 3 * (1 - t) ** 2 * t * b + 3 * (1 - t) * t ** 2 * c + t ** 3 * d
                     for a, b, c, d in zip(start, c1, c2, end))

    def draw_agent_links(self, cr):
        """An arc along the left of the agents' card from an agent to one it started and works with, in
        the collaboration colour, a dot at each end (its lights run in FlowLayer, as on the other active
        lines, in the same colour)."""
        self.agent_link_points = []
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        for user, used in self.drawn_agent_links():
            curve = self.agent_link_curve(user, used)
            start, c1, c2, base = curve
            self.agent_link_points.append((user, used, [self.bezier(curve, i / 24) for i in range(25)]))
            end = (base[0] + 7, base[1])                              # the box of the agent used

            def trace(cr, start=start, c1=c1, c2=c2, base=base, end=end):
                cr.move_to(*start)
                cr.curve_to(*c1, *c2, *base)
                cr.line_to(*end)
            if self.three_d:                                          # a cable, without sockets (Maprisma)
                map_3d.paint_cable(cr, trace, self.color("collab", 0.95), 1.8, self.palette_3d())
                cr.set_line_cap(cairo.LINE_CAP_ROUND)
            else:
                trace(cr)
                cr.set_source_rgba(*self.color("collab", 0.95))
                cr.set_line_width(1.8)
                cr.stroke()
            cr.set_source_rgba(*self.color("collab", 0.95))
            for x, y in (start, end):                                 # both agents take part
                cr.arc(x, y, 2.6, 0, 2 * math.pi)
                cr.fill()
        cr.set_line_cap(cairo.LINE_CAP_BUTT)

    def subagents_at(self, x, y):
        return next((n for n, (bx, by, bw, bh) in self.subagent_rects.items()
                     if bx <= x <= bx + bw and by <= y <= by + bh and n in self.subagents), None)

    def traffic_at(self, x, y):
        return next((n for n, (bx, by, bw, bh) in self.traffic_rects.items()
                     if bx <= x <= bx + bw and by <= y <= by + bh and n in self.traffic), None)

    def set_usage(self, usage):
        self.usage = usage
        self.queue_draw()

    def runtime_use(self, node):
        """gpu_usage.RuntimeUse of a local LLM box, or of the LLM serving a model box."""
        if self.usage is None or node.kind not in ("runtime", "model") or not node.id.count(":") >= 1:
            return None
        parts = node.id.split(":", 3)
        key = parts[1] if node.kind == "runtime" else (parts[2] if len(parts) > 3 and parts[1] == "runtime" else "")
        return self.usage.runtimes.get(key)

    def model_state(self, node, use=None) -> str | None:
        """A model box's state in its local LLM now: "loaded", "loading", "sleeping" or None."""
        use = use or self.runtime_use(node)
        if use is None:
            return None
        return use.models.get(node.label.lower()) or next(
            (value for name, value in use.models.items() if graph_model.model_key(name) == graph_model.model_key(node.label)),
            None)                    # listed by folder or file name, loaded under its id

    def loaded_edge(self, edge) -> bool:
        """A local LLM's line to a model it has loaded now (whether or not an agent uses it)."""
        if edge.kind != "serves" or edge.failed or not edge.source.startswith("runtime:"):
            return False
        node = next((n for n in self.graph.nodes if n.id == edge.target), None)
        return node is not None and node.kind == "model" and self.model_state(node) == "loaded"

    def set_graph(self, graph, headers):
        self.graph = graph
        self.connected_ids = map_columns.connected(graph)
        self.headers = list(headers)
        self.defaults = {e.target for e in graph.edges if e.kind == "default"}
        self.active = self.active_paths(graph)
        self.tints = self.model_tints(graph)
        if self.selected_edge and not any((e.source, e.target) == self.selected_edge for e in graph.edges):
            self.selected_edge = None
        self.hover = self.hot_icon = None
        ids = {n.id for n in graph.nodes}
        if any(i not in ids for i in self.selected):
            self.selected = [i for i in self.selected if i in ids]
            self.selection_changed()
        self.pinned = [i for i in self.pinned if i in ids]
        if self.keep_order() and self.on_layout is not None:
            self.on_layout()            # boxes new to the map: remembered at the end of their card
        self.set_content_height(int(self.needed_height() * self.zoom))
        self.queue_draw()

    @staticmethod
    def group_key(node) -> str:
        """The card a box is in: one per category, the models one per folder."""
        if node.kind == "mcp" and node.group == "online":
            return "mcp-online"               # MCP servers at a URL: a card of their own
        if node.kind in ("mcp", "skills"):
            return node.kind
        if node.kind == "agent":
            # Agents made for a local LLM have a card of their own (Maprisma's Local agents).
            return "agents-local" if node.group == "local" else "agents"
        if node.kind == "subagent":
            return "subagents"
        if node.kind == "cloud":
            return "online"
        if node.kind == "runtime":
            return "local"
        return f"models:{node.group or ''}"

    def all_groups(self, column: int, nodes=None) -> list:
        """[(key, boxes)] of a column (all its boxes, or `nodes`), each group in the user's order:
        column 0 MCP servers then skill sets, column 2 online providers then local LLMs, column 3
        one group per model folder ("+ N more" boxes last)."""
        groups = {}
        for node in self.graph.column(column) if nodes is None else nodes:
            groups.setdefault(self.group_key(node), []).append(node)
        first = {"mcp": 0, "mcp-online": 1, "skills": 2, "online": 0, "local": 1, "agents": 0, "agents-local": 1}
        keys = sorted(groups, key=lambda k: first.get(k, 0))      # stable: models folders keep their order
        return [(key, self.in_order(key, groups[key])) for key in keys]

    def in_order(self, key: str, nodes) -> list:
        """The boxes of a group in its saved order; boxes it does not know yet keep the map's order
        after them, and the "+ N more" box stays last."""
        saved = {node_id: i for i, node_id in enumerate(self.order.get(key, ()))}
        known = [n for n in nodes if n.id in saved and n.kind != "more"]
        new = [n for n in nodes if n.id not in saved and n.kind != "more"]
        return sorted(known, key=lambda n: saved[n.id]) + new + [n for n in nodes if n.kind == "more"]

    def keep_order(self) -> bool:
        """Remember the order of every group as it is now, new boxes at the end, so that a new
        connection (which changes the map's own order) moves nothing. True if it changed."""
        changed = False
        for column in range(4):
            for key, nodes in self.all_groups(column):
                ids = [n.id for n in nodes if n.kind != "more"]
                saved = list(self.order.get(key, ()))
                merged = saved + [i for i in ids if i not in saved]
                merged = merged[-ORDER_KEEP:] if len(merged) > ORDER_KEEP else merged
                if merged != saved:
                    self.order[key] = merged
                    changed = True
        return changed

    def default_layout(self):
        """Back to the map's own layout: cards in their columns and open, boxes in the map's order."""
        self.order, self.cards, self.collapsed = {}, {}, set()
        self.keep_order()
        self.layout_changed()

    def layout_changed(self):
        if self.on_layout is not None:
            self.on_layout()
        self.relayout()

    def groups(self, column: int) -> list:
        """The shown boxes of a column in groups (all_groups without the hidden boxes)."""
        return [map_columns.ordered(self, column, nodes) for _key, nodes in self.all_groups(column, self.shown(column))]

    def group_title(self, nodes) -> tuple[str, str]:
        """(title, detail) of a group's card: a model folder's card says which folder."""
        first = nodes[0]
        key = self.group_key(first)
        if key.startswith("models:"):
            return self.group_titles.get("models", ""), first.group or self.group_titles.get("online", "")
        return self.group_titles.get({"online": "cloud"}.get(key, key), ""), ""

    @staticmethod
    def card_height(rows: int) -> int:
        """A card's height for `rows` boxes; 0 rows: a collapsed card, its header only."""
        if rows <= 0:
            return CARD_HEAD
        return GROUP_LABEL_H + rows * NODE_H + max(0, rows - 1) * NODE_GAP + CARD_PAD

    def card_rows(self, nodes) -> int:
        """The boxes a card shows: none while it is collapsed; with its filter on, only the used ones."""
        key = self.group_key(nodes[0])
        return 0 if key in self.collapsed else len(self.card_nodes(key, nodes))

    def adds_of(self, nodes) -> list[tuple[str, str]]:
        """[(kind, target), ...] of a card's + cards (Maprisma's MapAddCard): MCP servers and skills
        always, a model folder's card for each local LLM that serves its models (Add model for it).
        Only while the app takes them (on_add), and not on a folded card."""
        if getattr(self, "on_add", None) is None or not nodes:
            return []
        key = self.group_key(nodes[0])
        if key in self.collapsed:
            return []
        if key in ("mcp", "mcp-online"):
            return [("mcp", "")]
        if key == "skills":
            return [("skills", "")]
        if key.startswith("models:"):
            ids = {n.id for n in nodes}
            allowed = getattr(self, "add_model_runtimes", None)
            runtimes = []
            for e in self.graph.edges:
                if e.kind == "serves" and e.target in ids and e.source.startswith("runtime:"):
                    rt_key = e.source.partition(":")[2]
                    if (allowed is None or rt_key in allowed) and rt_key not in runtimes:
                        runtimes.append(rt_key)
            return [("model", rt_key) for rt_key in runtimes]
        return []

    def add_of(self, nodes):
        """First (kind, target) of a card's + card, or None."""
        adds = self.adds_of(nodes)
        return adds[0] if adds else None

    def empty_model_runtimes(self) -> list[str]:
        """Installed local LLMs on the map that have no model card in column 3 yet (0 models):
        they still get + Add model rows in a Local models card so adding a model stays one click away."""
        if getattr(self, "on_add", None) is None or self.graph is None:
            return []
        layers = getattr(self, "layers", {"models"})
        mode_off = getattr(self, "mode_off", set())
        if "models" not in (layers - mode_off):
            return []
        shown_models = {n.id for n in self.shown(3) if n.kind == "model"}
        served = {e.source.partition(":")[2] for e in self.graph.edges
                  if e.kind == "serves" and e.source.startswith("runtime:") and e.target in shown_models}
        allowed = getattr(self, "add_model_runtimes", None)
        missing_rts = []
        for node in self.graph.column(2):
            if node.kind != "runtime" or node.status in ("missing", "not_installed"):
                continue
            rt_key = node.id.partition(":")[2]
            if allowed is not None and rt_key not in allowed:
                continue
            if rt_key not in served and rt_key not in missing_rts:
                missing_rts.append(rt_key)
        return missing_rts

    def empty_models_card_height(self) -> int:
        runtimes = self.empty_model_runtimes()
        if not runtimes:
            return 0
        if "models-local" in self.collapsed:
            return CARD_HEAD
        return GROUP_LABEL_H + len(runtimes) * ADD_H + max(0, len(runtimes) - 1) * NODE_GAP + CARD_PAD

    def card_box_height(self, nodes) -> int:
        """A card's height with its boxes and its + card."""
        rows = self.card_rows(nodes)
        if not rows:
            return self.card_height(rows)
        extra = len(getattr(self, "missing", {}).get(self.group_key(nodes[0]), []))
        adds = self.adds_of(nodes) if hasattr(self, "adds_of") else ([self.add_of(nodes)] if self.add_of(nodes) else [])
        return self.card_height(rows) + (extra + len(adds)) * (ADD_H + NODE_GAP)

    def online_model_in_use(self, index: int, edge, nodes: dict, active_edges: set) -> bool:
        """Whether an online cloud->model serves edge belongs to a model an agent actually uses."""
        if index in active_edges or edge.target in getattr(self, "defaults", ()):
            return True
        node = nodes.get(edge.target)
        return bool(node is not None and (node.active or node.status == "running"))

    def node_used(self, node_id: str) -> bool:
        """Connected (a line other than an offer or an unused online model's serves) or pinned."""
        if node_id in self.pinned:
            return True
        nodes = {n.id: n for n in self.graph.nodes}
        active_edges = {i for s in getattr(self, "active", {}).values() for i in s}
        for i, e in enumerate(self.graph.edges):
            if e.kind == "offer" or node_id not in (e.source, e.target):
                continue
            if e.kind == "serves" and e.source.startswith("cloud:") and not e.failed \
                    and not self.online_model_in_use(i, e, nodes, active_edges):
                continue
            return True
        return False

    def card_nodes(self, key: str, nodes) -> list:
        """A card's boxes as shown: all, or with its filter on (Maprisma's "Show only what is connected
        or pinned") only the used ones."""
        return [n for n in nodes if self.node_used(n.id)] if key in self.used_only else list(nodes)

    def toggle_used_only(self, key: str):
        (self.used_only.discard if key in self.used_only else self.used_only.add)(key)
        self.fit_pending = True
        self.relayout()
        self.queue_draw()
        if self.on_layout is not None:
            self.on_layout()

    def toggle_card(self, key: str):
        """Fold a card to its header, or open it again (saved with the map's layout). An opened card
        never lands on another one: the cards it would cover move down (make_room)."""
        if key in self.collapsed:
            self.collapsed.discard(key)
            self.make_room(key)
        else:
            self.collapsed.add(key)
        self.relayout()
        self.layout_changed()

    def make_room(self, key: str):
        """After the card `key` opens, no card lies on another one that did not before. A card placed by
        hand that the opened card now covers moves above it when there is free room there (a column's
        card can grow upwards, as the column stays centred), else down to the first place below it that
        is free of every card. Cards in their columns stay (they are where their column puts them): an
        opened card placed by hand that now covers one of them moves down past it itself."""
        earlier = dict(self.card_rects)         # every card before opening (pairs already on each other stay)
        before = earlier.get(key)
        size = getattr(self, "layout_size", None)
        if size is not None:
            self.layout(*size)                  # the opened card where it really is now (columns centre)
        if key not in self.card_rects or before is None:
            return
        rects = dict(self.card_rects)

        def meets(r1, r2) -> bool:
            return r1[0] < r2[0] + r2[2] and r2[0] < r1[0] + r1[2] and r1[1] < r2[1] + r2[3] and r2[1] < r1[1] + r1[3]

        def free_below(card, y, among) -> tuple:
            """`card` at y or lower: the first place that meets none of the cards `among` (each step
            jumps past every card it meets, so this ends after at most one step per card)."""
            x, _y, w, h = rects[card]
            place = (x, y, w, h)
            for _step in range(len(rects) + 1):
                hit = [rects[o] for o in among if o != card and meets(place, rects[o])]
                if not hit:
                    break
                place = (x, max(r[1] + r[3] for r in hit) + GROUP_GAP, w, h)
            return place

        def put(card, place):
            rects[card] = place
            self.cards[card] = [round(place[0]), round(place[1])]

        in_columns = [k for k in rects if k not in self.cards]
        if key in self.cards and any(meets(rects[key], rects[c]) and not meets(before, rects[c]) for c in in_columns):
            put(key, free_below(key, rects[key][1], in_columns))
        ax, ay, aw, ah = rects[key]
        for other in sorted(self.cards, key=lambda k: rects.get(k, (0, 0, 0, 0))[1]):
            if other == key or other not in rects or not meets(rects[other], rects[key]) \
                    or meets(rects[other], before):
                continue
            bx, by, bw, bh = rects[other]
            up = (bx, ay - GROUP_GAP - bh, bw, bh)
            if by < ay and up[1] >= 0 and not any(meets(up, rects[k]) for k in rects if k != other):
                put(other, up)
            else:
                put(other, free_below(other, ay + ah + GROUP_GAP, rects))
        # The column re-centred too: any card placed by hand that now meets a card it did not meet
        # before (one of its column's cards moved onto it, say) moves down to the next free place.
        def new_overlap(card) -> bool:
            return any(other != card and meets(rects[card], rects[other])
                       and not (card in earlier and other in earlier and meets(earlier[card], earlier[other]))
                       for other in rects)

        for _round in range(len(rects) + 1):
            moved = False
            for card in sorted(self.cards, key=lambda k: rects.get(k, (0, 0, 0, 0))[1]):
                if card != key and card in rects and new_overlap(card):
                    put(card, free_below(card, rects[card][1], rects))
                    moved = True
            if not moved:
                break

    def column_height(self, column: int) -> int:
        """The height of a column's cards that stay in it (a card moved by hand is out of it)."""
        heights = [self.card_box_height(g) for g in self.groups(column) if self.group_key(g[0]) not in self.cards]
        if column == 3 and "models-local" not in self.cards and hasattr(self, "empty_models_card_height"):
            empty_h = self.empty_models_card_height()
            if empty_h:
                heights.append(empty_h)
        return sum(heights) + max(0, len(heights) - 1) * GROUP_GAP

    def needed_height(self) -> int:
        if self.graph is None:
            return 0
        height = HEADER_H + PAD * 2 + max((self.column_height(c) for c in range(4)), default=0)
        for column in range(4):
            for nodes in self.groups(column):
                key = self.group_key(nodes[0])
                if key in self.cards:      # a card moved down by hand: the map is as tall as needed
                    height = max(height, self.cards[key][1] + self.card_box_height(nodes) + PAD)
        if "models-local" in self.cards and hasattr(self, "empty_model_runtimes") and self.empty_model_runtimes():
            height = max(height, self.cards["models-local"][1] + self.empty_models_card_height() + PAD)
        return int(height)

    # --- layout -----------------------------------------------------------------------

    def agent_slots(self) -> dict:
        """Where an agent box's symbols end, counted from the box's right edge, and the strip's
        width ("strip"): the same for every agent box."""
        meter = max([BATTERY_SLOT] + [self.text_width(label, "Sans 7.5") + 9 for label, *_rest in self.costs.values()])
        slots, offset = {}, STRIP_RIGHT
        for name, room in (("start", BUTTON_SLOT), ("halt", BUTTON_SLOT), ("meter", meter),
                           ("console", BUTTON_SLOT), ("subagents", MARK_SLOT), ("traffic", MARK_SLOT)):
            slots[name] = offset
            offset += room
        slots["strip"] = offset
        return slots

    def text_width(self, text: str, font: str) -> int:
        """Pixels `text` takes in `font` (measured once, kept)."""
        key = (text, font)
        if key not in self.text_widths:
            if self.measure is None:
                self.measure = PangoCairo.create_layout(cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)))
            self.measure.set_font_description(Pango.FontDescription.from_string(font))
            self.measure.set_width(-1)
            self.measure.set_text(text, -1)
            if len(self.text_widths) > 2000:
                self.text_widths.clear()
            self.text_widths[key] = self.measure.get_pixel_size()[0]
        return self.text_widths[key]

    def agent_width(self, nodes) -> int:
        """The width an agent box needs: its tile, its name or detail (at most TEXT_W_MAX) and the
        symbol strip."""
        text = 0
        for node in nodes:
            text = max(text, self.text_width(node.label, "Sans Bold 9"),
                       self.text_width(node.detail, "Sans 8") if node.detail else 0)
        return TILE_ROOM + min(text, TEXT_W_MAX) + TEXT_GAP + self.agent_slots()["strip"]

    def layout(self, width: int, height: int):
        self.layout_size = (width, height)      # kept: make_room lays the map out again at this size
        self.boxes = {}
        if self.graph is None:
            return 0, 0
        # Only columns with something to show take room; they share the width.
        empty_rts_all = self.empty_model_runtimes() if hasattr(self, "empty_model_runtimes") else []
        active = [c for c in range(4) if self.shown(c) or (c == 3 and empty_rts_all)]
        count = max(1, len(active))
        # Arrows between agents run along the left of their card: room for them when it is the first.
        room = AGENT_LINK_ROOM if self.agent_links and active and active[0] == 1 else 0
        width -= room
        # The other columns share the view's width (not a wider map's: that would widen them too).
        view = self.viewport_width() - room if self.viewport_width() > 0 else width
        base = view
        share = min(count, self.view_columns) if self.view_columns > 0 else count
        node_w = int(max(NODE_W_MIN, min(NODE_W_MAX, (base - 2 * PAD - (share - 1) * COLUMN_GAP_MIN) // share)))
        # A column with agents is as wide as its widest agent needs (name and symbols side by side).
        widths = {}
        for column in active:
            agents = [n for n in self.shown(column) if n.kind == "agent"]
            preferred = getattr(self, "column_widths", {}).get(column, node_w)
            widths[column] = max(preferred, self.agent_width(agents)) if agents else preferred
        total = sum(widths.values())
        gap = max(COLUMN_GAP_MIN, (width - 2 * PAD - total) // max(1, count - 1))
        gap = min(gap, COLUMN_GAP_MAX)   # few columns: keep them together, centred
        if count == 1:
            gap = 0
        used = total + (count - 1) * gap
        left = room + PAD + max(0, (width - 2 * PAD - used) // 2)
        # The least the columns need side by side: a view narrower than that scrolls sideways (relayout).
        self.min_width = room + 2 * PAD + total + (count - 1) * COLUMN_GAP_MIN
        self.column_x = {}
        self.summaries = {}
        self.status_rects = {}
        self.add_rects = {}
        self.missing_rects = {}
        self.group_labels = []
        self.group_rects = {}
        self.card_rects = {}
        self.folded = set()
        x = left
        for column in active:
            y = self.column_top(self.column_height(column), height, hub=column == 1)
            column_w = widths[column]
            card_w = column_w + 2 * CARD_PAD
            self.column_x[column] = x
            self.summaries[column] = (x - CARD_PAD, SUMMARY_TOP, card_w, SUMMARY_H)
            for nodes in self.groups(column):
                key = self.group_key(nodes[0])
                card_h = self.card_box_height(nodes)
                if key in self.cards:
                    # Put somewhere by hand: there, kept inside the map's width.
                    cx, cy = self.cards[key]
                    cx = max(0.0, min(float(cx), width - card_w))
                    cy = max(0.0, float(cy))
                else:
                    cx, cy = x - CARD_PAD, y
                    y += card_h + GROUP_GAP
                self.card_rects[key] = (cx, cy, card_w, card_h)
                title, detail = self.group_title(nodes)
                installed_n = sum(1 for n in nodes if n.kind != "more" and n.status != "missing")
                missing_n = sum(1 for n in nodes if n.kind != "more" and n.status == "missing")
                if not hasattr(self, "group_missing"):
                    self.group_missing = {}
                self.group_missing[key] = missing_n
                self.group_labels.append((key, (cx, cy, card_w, card_h), title, detail,
                                          installed_n, nodes[0].kind))
                by = cy + GROUP_LABEL_H
                for node in (nodes if key in self.collapsed else self.card_nodes(key, nodes)):
                    if key in self.collapsed:
                        # Folded: every box sits on the header, so its lines still reach the card.
                        self.boxes[node.id] = (cx + CARD_PAD, cy, column_w, CARD_HEAD)
                        self.folded.add(node.id)
                        continue
                    self.boxes[node.id] = (cx + CARD_PAD, by, column_w, NODE_H)
                    by += NODE_H + NODE_GAP
                if key not in self.collapsed and self.card_rows(nodes):
                    # Programs switched on but not installed (Maprisma's MapMissingCard), then the + cards.
                    for item in self.missing.get(key, []):
                        self.missing_rects[(item[0], item[1])] = ((cx + CARD_PAD, by, column_w, ADD_H), item)
                        by += ADD_H + NODE_GAP
                    adds = self.adds_of(nodes) if hasattr(self, "adds_of") else ([self.add_of(nodes)] if self.add_of(nodes) else [])
                    if adds:
                        self.add_rects[key] = []
                        for add in adds:
                            self.add_rects[key].append(((cx + CARD_PAD, by, column_w, ADD_H), add))
                            by += ADD_H + NODE_GAP
                if column == 3 and nodes[0].group:
                    self.group_rects[nodes[0].group] = (cx, cy, card_w, card_h)
            if column == 3 and empty_rts_all:
                key = "models-local"
                card_h = self.empty_models_card_height()
                if key in self.cards:
                    cx, cy = self.cards[key]
                    cx = max(0.0, min(float(cx), width - card_w))
                    cy = max(0.0, float(cy))
                else:
                    cx, cy = x - CARD_PAD, y
                    y += card_h + GROUP_GAP
                self.card_rects[key] = (cx, cy, card_w, card_h)
                if not hasattr(self, "group_missing"):
                    self.group_missing = {}
                self.group_missing[key] = 0
                title = self.group_titles.get("models", "Models")
                self.group_labels.append((key, (cx, cy, card_w, card_h), title, _("Local"), 0, "model"))
                if key not in self.collapsed:
                    by = cy + GROUP_LABEL_H
                    self.add_rects[key] = []
                    for rt_key in empty_rts_all:
                        self.add_rects[key].append(((cx + CARD_PAD, by, column_w, ADD_H), ("model", rt_key)))
                        by += ADD_H + NODE_GAP
            x += column_w + gap
        # Drawn in this order (the last on top): cards in their columns, then the ones moved by hand,
        # the latest last (self.cards keeps that order).
        moved = list(self.cards)
        self.group_labels.sort(key=lambda label: moved.index(label[0]) + 1 if label[0] in moved else 0)
        return node_w, gap

    def hidden(self) -> set:
        """Boxes of switched-off categories, and the unselected boxes of every
        category that has a selection (those come back while Shift is held)."""
        if self.graph is None:
            return set()
        off = graph_model.hidden_by_layers(self.graph, self.layers - self.mode_off,
                                           self.mode_hidden)
        if not self.selected or self.shift:
            return off
        return off      # a selection hides nothing: it grays the rest out (Maprisma), see highlighted()

    def selection_hidden(self) -> set:
        by_id = {n.id: n for n in self.graph.nodes}
        picked = {CATEGORY.get(by_id[i].kind) for i in self.selected if i in by_id}
        return {n.id for n in self.graph.nodes
                if CATEGORY.get(n.kind) in picked and n.id not in self.selected}

    def set_mode(self, off_layers, hidden_ids):
        """The header's setup choice: categories and boxes left out, on top of the
        user's own Show choices (which stay as they are)."""
        if (self.mode_off, self.mode_hidden) != (set(off_layers), set(hidden_ids)):
            self.fit_pending = True
        self.mode_off, self.mode_hidden = set(off_layers), set(hidden_ids)
        self.set_layers(self.layers)

    def set_layers(self, layers):
        if self.layers != set(layers):
            self.fit_pending = True
        self.layers = set(layers)
        if self.graph is not None:
            off = graph_model.hidden_by_layers(self.graph, self.layers - self.mode_off,
                                               self.mode_hidden)
            if any(i in off for i in self.selected):
                self.selected = [i for i in self.selected if i not in off]
                self.selection_changed()
        self.relayout()

    def shown(self, column: int) -> list:
        hidden = self.hidden()
        return [n for n in self.graph.column(column) if n.id not in hidden]

    def set_shift(self, held: bool):
        if held != self.shift:
            self.shift = held
            if self.selected:
                self.relayout()

    def follow_scrolling(self):
        """Short columns stay in the middle of what is visible: draw again on scrolling."""
        scroller = self.get_ancestor(Gtk.ScrolledWindow)
        adjustment = scroller.get_vadjustment() if scroller is not None else None
        if adjustment is None or adjustment is self.scroll_adjustment:
            return
        self.scroll_adjustment = adjustment
        adjustment.connect("value-changed", lambda *_: self.queue_draw())
        scroller.get_hadjustment().connect("value-changed", lambda *_: self.queue_draw())
        for axis in (scroller.get_hadjustment(), adjustment):
            self.axes[axis] = axis.get_page_size()
            axis.connect("changed", self.axis_changed)

    def axis_changed(self, axis):
        """Apply once GTK has allocated the new canvas, after any scroll clamping."""
        old, page = self.axes[axis], axis.get_page_size()
        self.axes[axis] = page
        if not page:
            return
        if axis in self.pending_center:
            point = self.pending_center.pop(axis)
            axis.set_value(point * self.zoom - page / 2)
        elif old and old != page:
            axis.set_value(axis.get_value() + (old - page) / 2)
        self.queue_draw()

    def request_fit(self):
        self.fit_pending = True
        self.queue_draw()

    def fit_width(self):
        if not self.min_width or not self.viewport_width():
            return
        page = self.scroll_adjustment.get_page_size() if self.scroll_adjustment else self.get_height()
        if page <= 0:
            return
        self.set_zoom(min(1.0, self.viewport_width() / self.min_width, page / max(1, self.needed_height())))
        self.pending_center.clear()
        for axis in self.axes:
            axis.set_value(0)
        if self.on_zoom is not None:
            self.on_zoom(self.zoom)


    def visible_rows(self, height: float) -> tuple[float, float]:
        """(top, height) of the part of the map in view, in map units (zoom undone)."""
        adjustment = self.scroll_adjustment
        if adjustment is None or adjustment.get_page_size() <= 0:
            return 0.0, height
        return adjustment.get_value() / self.zoom, adjustment.get_page_size() / self.zoom

    def column_top(self, column_height: float, height: float, hub: bool = False) -> float:
        """A column that fits the view sits in its middle (below the headings while they
        show); a taller one starts under its heading and scrolls with the map. The agents
        (hub) are always centred on the view: taller than it, their middle follows the view's
        middle while scrolling, kept inside the map (so at the top they start under the heading)."""
        top, visible = self.visible_rows(height)
        area_top = max(HEADER_H, top + PAD)
        area_h = top + visible - PAD - area_top
        if column_height > area_h and not hub:
            return HEADER_H
        y = area_top + (area_h - column_height) / 2
        return max(HEADER_H, min(y, height - PAD - column_height))

    def viewport_width(self) -> int:
        """The width the scrolled view shows (not the map's own, which grows when zoomed in)."""
        parent = self.get_ancestor(Gtk.Viewport) or self.get_parent()
        return parent.get_width() if parent is not None and parent.get_width() > 0 else self.get_width()

    def wanted_width(self) -> int:
        """The map's own width: zoomed in, wider than the view; columns that need more room than the
        view has (wide agent names), as wide as they need; else the view's (0)."""
        view = self.viewport_width()
        need = self.min_width if self.min_width > view else 0
        if self.zoom > 1:
            return int(max(view, need) * self.zoom)
        return int(need * self.zoom)

    def relayout(self):
        self.set_content_height(int(self.needed_height() * self.zoom))
        self.set_content_width(self.wanted_width())     # wider than the view: it scrolls sideways too
        self.queue_draw()

    def set_zoom(self, zoom: float):
        self.fit_pending = False
        zoom = min(2.0, zoom) if zoom > 0 else 1.0
        if zoom != self.zoom:
            for axis in self.axes:
                page = axis.get_page_size()
                if page > 0:
                    point = (axis.get_value() + page / 2) / self.zoom
                    if axis.get_upper() <= page:
                        point = (self.needed_height() if axis is self.scroll_adjustment else
                                 max(self.viewport_width(), self.min_width)) / 2
                    self.pending_center.setdefault(axis, point)
            self.zoom = zoom
            for axis in list(self.pending_center):
                extent = self.needed_height() if axis is self.scroll_adjustment else max(self.viewport_width(), self.min_width)
                if extent * zoom <= axis.get_page_size():
                    self.pending_center.pop(axis)
            self.relayout()

    def zoom_step(self, direction: int) -> float:
        """The next zoom step in or out (direction +1 / -1)."""
        if direction > 0:
            return next((z for z in ZOOM_STEPS if z > self.zoom + 1e-8), 2.0)
        return next((z for z in reversed(ZOOM_STEPS) if z < self.zoom - 1e-8), self.zoom)

    def on_scroll(self, controller, _dx, dy):
        ctrl = bool(controller.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK)
        if ctrl == self.wheel_zoom or not dy:
            return False
        self.set_zoom(self.zoom_step(-1 if dy > 0 else 1))
        if self.on_zoom is not None:
            self.on_zoom(self.zoom)
        return True

    def to_pixels(self, rect):
        return tuple(v * self.zoom for v in rect)

    # --- hover ---------------------------------------------------------------------------

    # --- lines ----------------------------------------------------------------------------------

    def edge_points(self, edge):
        """(x1, y1, x2, y2) of a line between two boxes, from the box sides that face each other."""
        sx, sy, sw, sh = self.boxes[edge.source]
        tx, ty, tw, th = self.boxes[edge.target]
        if sx < tx:
            return sx + sw, sy + sh / 2, tx, ty + th / 2
        return sx, sy + sh / 2, tx + tw, ty + th / 2

    def model_users(self, runtime_id: str, model_id: str) -> list:
        """The agents that use this model of this local LLM (their own setting: an agent → model
        line and a line to the local LLM)."""
        if self.graph is None:
            return []
        users = [e.source for e in self.graph.edges if e.kind == "default" and e.target == model_id]
        return [a for a in dict.fromkeys(users)
                if any(e.source == a and e.target == runtime_id and e.kind in ("uses", "available")
                       for e in self.graph.edges)]

    def model_busy(self, runtime_id: str, model_id: str) -> list:
        """Why this model may not be moved away now: a program outside the map uses it, or an agent
        that uses it runs. Only loaded (kept in memory, nobody working with it) is free. Empty: free."""
        if self.graph is None or not runtime_id.startswith("runtime:"):
            return []                  # an online model: the switch counts from the agent's next start
        nodes = {n.id: n for n in self.graph.nodes}
        why = []
        outside = self.outside.get(runtime_id, {}).get(model_id)
        if outside:
            why.append(outside)
        why += [nodes[a].label for a in self.model_users(runtime_id, model_id)
                if a in nodes and nodes[a].status == "running"]
        return why

    def movable_edge(self, edge) -> bool:
        """An agent's line to a local LLM (can be moved to another) or to an MCP server (can be
        removed), or a local LLM's line to a model that agents use (can be moved to another model)."""
        if edge.kind == "serves" and not edge.failed and self.kind_of(edge.source) in ("runtime", "cloud") \
                and self.kind_of(edge.target) == "model":
            # A model agents use, or one that is only loaded (unload it, or load another instead).
            return bool(self.model_users(edge.source, edge.target)) or self.loaded_edge(edge)
        if self.kind_of(edge.source) != "agent":
            return False
        if edge.kind == "failed":
            return self.kind_of(edge.target) in ("runtime", "mcp", "skills")
        return (edge.kind in ("uses", "available") and self.kind_of(edge.target) in ("runtime", "cloud")) \
            or (edge.kind in ("mcp", "skills") and self.kind_of(edge.target) in ("mcp", "skills"))

    def curve_point(self, edge, t: float) -> tuple[float, float]:
        """A point on the line's curve (t from 0 at the source to 1 at the target)."""
        if edge.kind == "agent-link":
            return self.bezier(self.agent_link_curve(edge.source, edge.target), t)
        x1, y1, x2, y2 = self.edge_points(edge)
        bend = (x2 - x1) * 0.5
        px = (1 - t) ** 3 * x1 + 3 * (1 - t) ** 2 * t * (x1 + bend) + 3 * (1 - t) * t ** 2 * (x2 - bend) + t ** 3 * x2
        py = (1 - t) ** 3 * y1 + 3 * (1 - t) ** 2 * t * y1 + 3 * (1 - t) * t ** 2 * y2 + t ** 3 * y2
        return px, py

    def draw_hooks(self, cr):
        """The hooks: a grip filled in the hook colour at each movable end (a dark dot in its middle),
        with a soft halo; the clicked line's is larger and ringed in the text colour."""
        moving = self.link is not None and (self.link.get("relink") or self.link.get("remodel")) and self.link["drawing"]
        for edge in self.hooked_edges():
            _x1, _y1, x2, y2 = self.edge_points(edge)
            picked = (edge.source, edge.target) == self.selected_edge
            alpha = 0.35 if moving and picked else 1.0
            radius = HOOK_R + (1.5 if picked else 0)
            cr.arc(x2, y2, radius + 4, 0, 2 * math.pi)              # a halo, so it stands out on any line
            cr.set_source_rgba(*self.color("hook", 0.22 * alpha))
            cr.fill()
            cr.arc(x2, y2, radius, 0, 2 * math.pi)
            cr.set_source_rgba(*self.color("hook", alpha))
            cr.fill_preserve()
            cr.set_source_rgba(*self.color("fg" if picked else "bg", alpha))
            cr.set_line_width(2 if picked else 1.5)
            cr.stroke()
            cr.arc(x2, y2, 2.2, 0, 2 * math.pi)                    # the grip's dot
            cr.set_source_rgba(*self.color("bg", 0.9 * alpha))
            cr.fill()

    MARKER_PLACES = (0.5, 0.38, 0.62, 0.28, 0.72, 0.2, 0.8)   # where on its line a "!" may go

    def place_markers(self, edges) -> list:
        """[(edge, t, x, y)]: where the "!" of each failed line goes, apart from each other."""
        placed = []
        for edge in sorted(edges, key=lambda e: e.failed != "error"):     # errors first: they keep the middle
            for t in self.MARKER_PLACES:
                mx, my = self.curve_point(edge, t)
                if all(math.hypot(mx - px, my - py) >= 18 for _e, _t, px, py in placed):
                    break
            placed.append((edge, t, mx, my))
        return placed

    def draw_markers(self, cr, edges):
        """A "!" on every failed line (click the line for its hints), apart from each other."""
        self.marker_points = []
        self.marker_holes = {}
        for edge, _t, mx, my in self.place_markers(edges):
            self.marker_points.append(((edge.source, edge.target), mx, my))
            self.paint_marker(cr, edge, mx, my)

    def paint_marker(self, cr, edge, mx, my):
        color = "red" if edge.failed == "error" else "yellow"
        cr.arc(mx, my, 7.5, 0, 2 * math.pi)
        cr.set_source_rgba(*self.color("bg"))
        cr.fill_preserve()
        cr.set_source_rgba(*self.color(color))
        cr.set_line_width(1.8)
        cr.stroke()
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.move_to(mx, my - 3.8)
        cr.line_to(mx, my + 0.9)
        cr.stroke()
        cr.set_line_cap(cairo.LINE_CAP_BUTT)
        cr.arc(mx, my + 3.4, 1.0, 0, 2 * math.pi)
        cr.fill()

    def edge_distance(self, edge, x, y) -> float:
        """How far (x, y) is from the line, sampled along its curve."""
        x1, y1, x2, y2 = self.edge_points(edge)
        bend = (x2 - x1) * 0.5
        best = math.inf
        for step in range(25):
            t = step / 24
            # Cubic Bézier with control points (x1 + bend, y1) and (x2 - bend, y2).
            px = (1 - t) ** 3 * x1 + 3 * (1 - t) ** 2 * t * (x1 + bend) + 3 * (1 - t) * t ** 2 * (x2 - bend) + t ** 3 * x2
            py = (1 - t) ** 3 * y1 + 3 * (1 - t) ** 2 * t * y1 + 3 * (1 - t) * t ** 2 * y2 + t ** 3 * y2
            best = min(best, math.hypot(px - x, py - y))
        return best

    def offer_at(self, x, y, reach: float = 6):
        """(agent name, provider name) of a shown "offer" line under the pointer, or None."""
        lit = self.highlighted()[1]
        for index, edge in enumerate(self.graph.edges if self.graph else []):
            if edge.kind != "offer" or lit is None or index not in lit or edge.source not in self.boxes \
                    or edge.target not in self.boxes:
                continue
            if self.edge_distance(edge, x, y) < reach:
                names = {n.id: n.label for n in self.graph.nodes}
                return names.get(edge.source, edge.source), names.get(edge.target, edge.target)
        return None

    def edge_at(self, x, y, reach: float = 6):
        best, best_dist = None, reach
        for edge in self.graph.edges if self.graph else []:
            if not self.movable_edge(edge) or edge.source not in self.boxes or edge.target not in self.boxes:
                continue
            dist = self.edge_distance(edge, x, y)
            if dist < best_dist:
                best, best_dist = (edge.source, edge.target), dist
        return best

    def near_selected_edge(self, x, y, reach: float = 10) -> bool:
        """On the selected line (its handle included), even where other lines end at the same box."""
        edge = next((e for e in self.graph.edges if (e.source, e.target) == self.selected_edge), None) \
            if self.graph and self.selected_edge else None
        return edge is not None and edge.source in self.boxes and edge.target in self.boxes \
            and edge.source not in self.folded and edge.target not in self.folded \
            and self.edge_distance(edge, x, y) <= reach

    def hooked_edges(self) -> list:
        """The lines that show a hook: the clicked one, and every movable line of a selected box. None
        on a folded card: its boxes share the header, so a hook there could not say which line it is."""
        if not self.graph:
            return []
        return [e for e in self.graph.edges if e.source in self.boxes and e.target in self.boxes
                and e.source not in self.folded and e.target not in self.folded
                and ((e.source, e.target) == self.selected_edge
                     or (self.movable_edge(e) and (e.source in self.selected or e.target in self.selected)))]

    def hook_at(self, x, y, reach: float = HOOK_R + 4):
        """The line whose hook is at (x, y), or None."""
        best, best_dist = None, reach
        for edge in self.hooked_edges():
            _x1, _y1, x2, y2 = self.edge_points(edge)
            dist = math.hypot(x2 - x, y2 - y)
            if dist <= best_dist:
                best, best_dist = (edge.source, edge.target), dist
        return best

    def on_right_click(self, _gesture, _count, x, y):
        x, y = x / self.zoom, y / self.zoom
        node_id = self.node_at(x, y)
        if node_id is not None and self.on_context is not None:
            self.on_context(node_id, self.to_pixels(self.boxes[node_id]))

    # --- drawing a connection ---------------------------------------------------------------

    def kind_of(self, node_id):
        node = next((n for n in self.graph.nodes if n.id == node_id), None) if self.graph else None
        return node.kind if node else None

    def link_target_ok(self, source: str, target: str) -> bool:
        """Agent ↔ installed local runtime or MCP server, in either direction; a model line: another
        model of the same local LLM."""
        if self.link and self.link.get("remodel"):
            return target != self.link["remodel"] and self.kind_of(target) == "model" and any(
                e.kind == "serves" and e.source == source and e.target == target for e in self.graph.edges)
        if self.link and self.link.get("relink"):
            # Moving a line: to another installed local LLM (an MCP line can only be removed).
            if self.kind_of(target) != "runtime" or target == self.link["relink"] \
                    or self.kind_of(self.link["relink"]) != "runtime":
                return False
            node = next(n for n in self.graph.nodes if n.id == target)
            return node.status != "missing"
        kinds = {self.kind_of(source), self.kind_of(target)}
        if kinds in ({"agent", "mcp"}, {"agent", "skills"}):
            return True
        if self.kind_of(source) in ("runtime", "cloud") and self.kind_of(target) == "model":
            # From a local LLM or an online provider to one of its models: agents get that model.
            return any(e.kind == "serves" and e.source == source and e.target == target for e in self.graph.edges)
        if kinds == {"agent", "model"}:
            # An agent and a model of a provider it is connected to: it uses that model.
            agent, model = (source, target) if self.kind_of(source) == "agent" else (target, source)
            return self.pick_for(agent, model) is not None
        if kinds == {"agent", "cloud"}:
            return True                 # an agent to an online provider: its sign-in
        if kinds != {"agent", "runtime"}:
            return False
        runtime = source if self.kind_of(source) == "runtime" else target
        node = next(n for n in self.graph.nodes if n.id == runtime)
        return node.status != "missing"

    def on_link_begin(self, gesture, x, y):
        x, y = x / self.zoom, y / self.zoom
        hook = self.hook_at(x, y)
        if hook is not None:
            self.selected_edge = hook          # a hook is grabbed at once: its line is the one moved
        card = self.card_header_at(x, y) if hook is None else None
        if card is not None:
            # A card's header: dragging it moves the card anywhere on the map.
            cx, cy, _w, _h = self.card_rects[card]
            self.link = {"card": card, "origin": (cx, cy), "start": (x, y), "x": x, "y": y, "target": None,
                         "drawing": False}
            return
        if hook is not None or self.near_selected_edge(x, y):
            source, target = self.selected_edge
            if self.kind_of(source) in ("runtime", "cloud"):   # a model line (local or online): its model end moves
                self.link = {"from": source, "remodel": target, "start": (x, y), "x": x, "y": y, "target": None,
                             "drawing": False}
                return
            self.link = {"from": source, "relink": target, "start": (x, y), "x": x, "y": y, "target": None,
                         "drawing": False}
            return
        node_id = self.node_at(x, y)
        if node_id is not None and self.kind_of(node_id) == "model" and self.move_target_ok is not None \
                and any(self.move_target_ok(node_id, f) for f in self.group_rects):
            self.link = {"from": node_id, "move": True, "start": (x, y), "x": x, "y": y, "target": None,
                         "drawing": False}
            return
        if node_id is None and getattr(self, "axes", None):
            # Gesture offsets move with the scrolled canvas. Surface coordinates stay fixed.
            self.pan_start = gesture_position(gesture)
            self.pan = {axis: axis.get_value() for axis in self.axes}
            self.link = None
            return
        if node_id is None or self.kind_of(node_id) == "more":
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            self.link = None
            return
        # Every box can be moved inside its card (a new place in its order); some also draw lines.
        only = self.kind_of(node_id) not in ("agent", "runtime", "cloud", "mcp", "skills", "model")
        self.link = {"from": node_id, "start": (x, y), "x": x, "y": y, "target": None, "drawing": False,
                     "order_only": only}

    def on_link_update(self, gesture, dx, dy):
        if getattr(self, "pan", None):
            ok, x, y = gesture_position(gesture)
            if ok and self.pan_start[0]:
                dx, dy = x - self.pan_start[1], y - self.pan_start[2]
            if gesture.is_recognized() and (abs(dx) + abs(dy) >= 5 or gesture.get_sequence_state(
                    gesture.get_last_updated_sequence()) == Gtk.EventSequenceState.CLAIMED):
                gesture.set_state(Gtk.EventSequenceState.CLAIMED)
                self.set_cursor_from_name("grabbing")
                for axis, origin in self.pan.items():
                    axis.set_value(origin - (dy if axis is self.scroll_adjustment else dx))
            return
        if self.link is None:
            return
        dx, dy = dx / self.zoom, dy / self.zoom
        if not self.link["drawing"]:
            if abs(dx) + abs(dy) < 8:
                return
            self.link["drawing"] = True
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)   # a drag, not a click
        x0, y0 = self.link["start"]
        self.link["x"], self.link["y"] = x0 + dx, y0 + dy
        if self.link.get("card"):
            ox, oy = self.link["origin"]
            self.cards.pop(self.link["card"], None)          # last in the order: drawn on top
            self.cards[self.link["card"]] = [round(ox + dx), round(oy + dy)]
            self.set_cursor_from_name("grabbing")
            self.queue_draw()
            return
        self.link["slot"] = self.order_slot(self.link["from"], self.link["x"], self.link["y"]) \
            if not self.link.get("relink") and not self.link.get("remodel") else None
        if self.link["slot"] is not None or self.link.get("order_only"):
            self.link["target"] = None           # inside its own card: a new place, not a line
            if self.hover is not None:
                self.set_hover(None)             # the box under it is not lit (only the separators)
            self.set_cursor_from_name("grabbing")
            self.queue_draw()
            return
        self.set_cursor_from_name("crosshair")
        if self.link.get("move"):
            self.link["target"] = self.folder_at(self.link["x"], self.link["y"], self.link["from"])
            self.queue_draw()
            return
        target = self.node_at(self.link["x"], self.link["y"])
        self.link["target"] = target if target and self.link_target_ok(self.link["from"], target) else None
        self.queue_draw()

    def folder_at(self, x, y, model_id):
        """The model folder whose group is at (x, y), when the model may go there."""
        for folder, (gx, gy, gw, gh) in self.group_rects.items():
            if gx - 6 <= x <= gx + gw + 6 and gy - 6 <= y <= gy + gh + 6:
                return folder if self.move_target_ok(model_id, folder) else None
        return None

    def on_link_end(self, _gesture, _dx, _dy):
        self.pan = None
        link, self.link = self.link, None
        self.set_cursor_from_name(None)
        self.queue_draw()
        if link and link.get("card"):
            if link["drawing"]:
                self.layout_changed()            # the card stays where it was let go
            return
        if link and link.get("slot") is not None and link["drawing"]:
            self.reorder(link["from"], link["slot"])
            self.selected = [link["from"]]               # the moved box alone is selected
            self.selection_changed()
            return
        if link and link.get("order_only"):
            return
        if link and link.get("move"):
            if link["drawing"] and link["target"] and self.on_move is not None:
                self.on_move(link["from"], link["target"], self.to_pixels(self.group_rects[link["target"]]))
            return
        if link and link.get("remodel") and link["drawing"] and self.on_remodel is not None:
            # Let go on another model of this local LLM: its users move there. Empty space: they
            # are disconnected from the local LLM.
            if link["target"]:
                self.on_remodel(link["from"], link["remodel"], link["target"])
            elif self.node_at(link["x"], link["y"]) is None:
                self.on_remodel(link["from"], link["remodel"], None)
            self.selected_edge = None
            return
        if link and link.get("relink") and link["drawing"] and self.on_relink is not None:
            # Let go on another local LLM: move the line. Anywhere else: remove it.
            if link["target"]:
                self.on_relink(link["from"], link["relink"], link["target"])
            elif self.node_at(link["x"], link["y"]) is None:
                self.on_relink(link["from"], link["relink"], None)
            return
        if link and link["drawing"] and link["target"] and self.kind_of(link["from"]) in ("runtime", "cloud") \
                and self.kind_of(link["target"]) == "model":
            if self.on_attach is not None:
                self.on_attach(link["from"], link["target"])
            return
        if link and link["drawing"] and link["target"] and {self.kind_of(link["from"]), self.kind_of(link["target"])} \
                == {"agent", "model"}:
            a, b = link["from"], link["target"]
            agent, model = (a, b) if self.kind_of(a) == "agent" else (b, a)
            pick = self.pick_for(agent, model)
            if pick is not None and self.on_pick_model is not None:
                self.on_pick_model(*pick)
            return
        if link and link["drawing"] and link["target"] and self.on_link is not None:
            a, b = link["from"], link["target"]
            agent, runtime = (a, b) if self.kind_of(a) == "agent" else (b, a)
            self.on_link(agent, runtime)

    def siblings(self, node_id) -> list:
        """The other shown boxes of a box's card, top to bottom ("+ N more" boxes left out)."""
        node = next((n for n in self.graph.nodes if n.id == node_id), None)
        if node is None:
            return []
        key = self.group_key(node)
        return [n.id for column in range(4) for k, nodes in self.all_groups(column, self.shown(column))
                if k == key for n in nodes if n.id != node_id and n.kind != "more" and n.id in self.boxes]

    def order_slot(self, node_id, x, y):
        """While a box is dragged inside its own card: the place among the other boxes it would go to
        (0 = first), else None."""
        node = next((n for n in self.graph.nodes if n.id == node_id), None)
        rect = self.card_rects.get(self.group_key(node)) if node is not None else None
        if rect is None:
            return None
        cx, cy, cw, ch = rect
        if not (cx <= x <= cx + cw and cy + CARD_HEAD <= y <= cy + ch):
            return None
        return sum(1 for other in self.siblings(node_id) if self.boxes[other][1] + NODE_H / 2 < y)

    def reorder(self, node_id, slot: int):
        """Put a box at a new place in its card (slot among the other shown boxes) and keep it there."""
        node = next((n for n in self.graph.nodes if n.id == node_id), None)
        if node is None:
            return
        if node.column in getattr(self, "priority_columns", ()):
            if getattr(self, "on_sorted_drag", None):
                self.on_sorted_drag()
            return
        key = self.group_key(node)
        others = self.siblings(node_id)
        order = [i for i in self.order.get(key, ()) if i != node_id]
        for i in others:                          # every shown box is in the order (keep_order)
            if i not in order:
                order.append(i)
        if slot < len(others):
            order.insert(order.index(others[slot]), node_id)
        elif others:
            order.insert(order.index(others[-1]) + 1, node_id)
        else:
            order.append(node_id)
        if order != self.order.get(key):
            self.order[key] = order
            self.layout_changed()

    def order_bar(self, node_id, slot: int):
        """(x, y) of the bar for `slot` among the other boxes of `node_id`'s card."""
        others = self.siblings(node_id)
        if slot < len(others):
            bx, by, _bw, _bh = self.boxes[others[slot]]
            return bx, by - NODE_GAP / 2
        if others:
            bx, by, _bw, bh = self.boxes[others[-1]]
            return bx, by + bh + NODE_GAP / 2
        return self.boxes[node_id][0], self.boxes[node_id][1]

    def draw_order(self, cr, link):
        """A box being moved inside its card: a faint separator at every place it can go, a bold bar
        where it would go now, the box following the pointer."""
        node_id, slot = link["from"], link.get("slot")
        if slot is not None:
            _x, _y, w, _h = self.boxes[node_id]
            cr.set_source_rgba(*self.color("accent", 0.3))
            for place in range(len(self.siblings(node_id)) + 1):
                if place != slot:
                    bx, bar_y = self.order_bar(node_id, place)
                    self.rounded(cr, bx + 8, bar_y - 0.75, w - 16, 1.5, 0.75)
                    cr.fill()
            bx, bar_y = self.order_bar(node_id, slot)
            cr.set_source_rgba(*self.color("accent", 0.95))
            self.rounded(cr, bx, bar_y - 1.5, w, 3, 1.5)
            cr.fill()
            for end in (bx, bx + w):
                cr.arc(end, bar_y, 3.5, 0, 2 * math.pi)
                cr.fill()
        self.draw_ghost(cr, link)

    def draw_link(self, cr):
        """The line being drawn, and the boxes it may end on."""
        link = self.link
        if not link or not link["drawing"] or link.get("card") or link["from"] not in self.boxes:
            return
        if link.get("slot") is not None or link.get("order_only"):
            self.draw_order(cr, link)
            return
        if link.get("move"):
            self.draw_move(cr, link)
            return
        for node in self.graph.nodes:
            if node.id in self.boxes and node.id not in self.folded and self.link_target_ok(link["from"], node.id):
                x, y, w, h = self.boxes[node.id]
                self.rounded(cr, x - 2, y - 2, w + 4, h + 4, self.radius + 2)
                cr.set_source_rgba(*self.color("accent", 0.9 if node.id == link["target"] else 0.35))
                cr.set_line_width(2.5 if node.id == link["target"] else 1.2)
                cr.set_dash([] if node.id == link["target"] else [4, 3])
                cr.stroke()
                cr.set_dash([])
        sx, sy, sw, sh = self.boxes[link["from"]]
        x1 = sx + sw if link["x"] > sx + sw / 2 else sx
        y1 = sy + sh / 2
        x2, y2 = link["x"], link["y"]
        bend = (x2 - x1) * 0.5

        def trace(cr):
            cr.move_to(x1, y1)
            cr.curve_to(x1 + bend, y1, x2 - bend, y2, x2, y2)
        if self.three_d:                    # the cable being drawn floats with its shadow
            map_3d.paint_cable(cr, trace, self.color("accent", 0.95), 2.2, self.palette_3d(), dash=[6, 4])
        else:
            cr.set_source_rgba(*self.color("accent", 0.95))
            cr.set_line_width(2.2)
            cr.set_dash([6, 4])
            trace(cr)
            cr.stroke()
            cr.set_dash([])
        cr.set_source_rgba(*self.color("accent", 0.95))
        cr.arc(x2, y2, 4, 0, 2 * math.pi)
        cr.fill()

    def draw_move(self, cr, link):
        """A model being moved: the folders it may go to framed, the box following the pointer."""
        for folder, (gx, gy, gw, gh) in self.group_rects.items():
            if not self.move_target_ok(link["from"], folder):
                continue
            target = folder == link["target"]
            self.rounded(cr, gx - 5, gy - 5, gw + 10, gh + 10, self.radius + 3)
            if target:
                cr.set_source_rgba(*self.color("accent", 0.10))
                cr.fill_preserve()
            cr.set_source_rgba(*self.color("accent", 0.9 if target else 0.4))
            cr.set_line_width(2.2 if target else 1.2)
            cr.set_dash([] if target else [4, 3])
            cr.stroke()
            cr.set_dash([])
        self.draw_ghost(cr, link)

    def draw_ghost(self, cr, link):
        """The dragged box, following the pointer."""
        _sx, _sy, sw, sh = self.boxes[link["from"]]
        x, y = link["x"] - sw / 2, link["y"] - sh / 2
        self.rounded(cr, x, y, sw, sh, self.radius)
        cr.set_source_rgba(*self.color("bg", 0.9))
        cr.fill_preserve()
        cr.set_source_rgba(*self.color("accent", 0.9))
        cr.set_line_width(1.5)
        cr.set_dash([5, 3])
        cr.stroke()
        cr.set_dash([])
        node = next(n for n in self.graph.nodes if n.id == link["from"])
        layout = PangoCairo.create_layout(cr)
        layout.set_font_description(Pango.FontDescription.from_string("Sans 9"))
        layout.set_width(int((sw - 20) * Pango.SCALE))
        layout.set_ellipsize(Pango.EllipsizeMode.END)
        layout.set_text(node.label, -1)
        cr.set_source_rgba(*self.color("fg"))
        cr.move_to(x + 10, y + (sh - layout.get_pixel_size()[1]) / 2)
        PangoCairo.show_layout(cr, layout)

    def moving_box(self) -> bool:
        """A box is being moved inside its card: no other box is hovered, lit or a target then (only
        the separators show where it goes)."""
        link = self.link
        return bool(link and link.get("drawing") and (link.get("slot") is not None or link.get("order_only")))

    def on_motion(self, controller, x, y):
        if self.moving_box():
            return
        x, y = x / self.zoom, y / self.zoom
        self.set_shift(bool(controller.get_current_event_state() & Gdk.ModifierType.SHIFT_MASK))
        found = self.node_at(x, y)
        header = self.card_header_at(x, y) if found is None else None
        self.set_cursor_from_name("pointer" if found else "grab" if header else None)
        self.set_hover(found)
        hot = next(((name, found) for name in ICON_RECTS
                    if found in getattr(self, name, {}) and inside_rect(getattr(self, name)[found], x, y)), None)
        if hot != self.hot_icon:
            self.hot_icon = hot
            self.queue_draw()
        if header is not None:
            self.set_tooltip_text(self.card_tip)
            return
        pin = self.pin_at(x, y)
        if pin is not None:
            self.set_tooltip_text(self.pin_tips[1 if pin in self.pinned else 0])
        start = self.start_at(x, y)
        battery = next((n for n, (bx, by, bw, bh) in self.battery_rects.items()
                        if bx <= x <= bx + bw and by <= y <= by + bh and n in self.batteries), None)
        stop = self.stop_at(x, y)
        used = next((n for n, (ux, uy, uw, uh) in getattr(self, "used_rects", {}).items()
                     if ux <= x <= ux + uw and uy <= y <= uy + uh), None)
        setup = next((n for n, (ux, uy, uw, uh) in getattr(self, "setup_rects", {}).items()
                      if ux <= x <= ux + uw and uy <= y <= uy + uh), None)
        if used is not None:
            self.set_tooltip_text(self.used_tip(self.used_in.get(used.partition(":")[2], 0)))
        elif setup is not None:
            self.set_tooltip_text(self.setup_tip)
        elif self.halt_at(x, y) is not None:
            self.set_tooltip_text(self.halt_tip)
        elif stop is not None and len(self.start_tips) > 2:
            self.set_tooltip_text(self.start_tips[3 if stop.startswith("runtime:") and len(self.start_tips) > 3 else 2])
        elif self.console_at(x, y) is not None:
            self.set_tooltip_text(self.start_tips[1])
        elif start is not None and self.start_state is not None:
            self.set_tooltip_text(self.start_tips[1 if self.start_state(start) == "show" else 0])
        elif battery is not None:
            self.set_tooltip_text(self.batteries[battery][2])
        elif (paid := self.cost_at(x, y)) is not None:
            self.set_tooltip_text(self.costs[paid][1])
        elif (moving := self.traffic_at(x, y)) is not None and self.traffic_tip is not None:
            self.set_tooltip_text(self.traffic_tip(moving))
        elif (helped := self.subagents_at(x, y)) is not None and self.subagents_tip is not None:
            self.set_tooltip_text(self.subagents_tip(helped))
        elif found is None and (pair := self.agent_link_at(x, y)) is not None and self.agent_link_tip is not None:
            self.set_tooltip_text(self.agent_link_tip(*pair))
        elif found is not None and self.kind_of(found) == "subagent":
            # A subagent's box: its whole task (the box cuts it short) and what it is.
            node = next(n for n in self.graph.nodes if n.id == found)
            self.set_tooltip_text("\n".join(p for p in (node.label, node.detail) if p))
        elif pin is None and found is None and self.offer_tip and (offer := self.offer_at(x, y)) is not None:
            self.set_tooltip_text(self.offer_tip.format(*offer))
        elif pin is None and ((edge := self.hook_at(x, y)) is not None
                              or (found is None and (edge := self.edge_at(x, y)) is not None)):
            # A hook, or a line that can be moved: what to do with it (the cursor says it can be grabbed).
            source, target = edge
            broken = any((e.source, e.target) == edge and e.failed for e in self.graph.edges)
            if self.kind_of(target) == "subagent":
                self.set_tooltip_text(None)    # a line to a subagent: nothing to do with it
            elif broken and len(self.edge_tips) > 6:
                self.set_tooltip_text(self.edge_tips[6])
            elif self.kind_of(source) in ("runtime", "cloud"):
                names = ", ".join(n.label for n in self.graph.nodes if n.id in self.model_users(source, target))
                busy = self.model_busy(source, target)
                tip = (4 if self.kind_of(source) == "cloud" else 1) if names and not busy else 2 if names else 3
                self.set_tooltip_text(self.edge_tips[min(tip, len(self.edge_tips) - 1)].format(names))
            elif self.kind_of(target) == "cloud" and len(self.edge_tips) > 5:
                self.set_tooltip_text(self.edge_tips[5])
            else:
                self.set_tooltip_text(self.edge_tips[0])
            self.set_cursor_from_name("grab" if edge == self.selected_edge or edge == self.hook_at(x, y)
                                      else "pointer")
        elif pin is None:
            self.set_tooltip_text(None)        # no tooltip left over from a button the pointer left

    def pin_at(self, x, y):
        """The node whose pin is at (x, y) in map units, or None."""
        for node_id, (px, py, pw, ph) in self.pin_rects.items():
            if px <= x <= px + pw and py <= y <= py + ph:
                return node_id
        return None

    def stop_at(self, x, y):
        for node_id, (sx, sy, sw, sh) in self.stop_rects.items():
            if sx <= x <= sx + sw and sy <= y <= sy + sh:
                return node_id
        return None

    def halt_at(self, x, y):
        """The agent box whose stop button for its instances outside this window is at (x, y)."""
        for node_id, (sx, sy, sw, sh) in self.halt_rects.items():
            if sx <= x <= sx + sw and sy <= y <= sy + sh:
                return node_id
        return None

    def console_at(self, x, y):
        """The agent box whose console is at (x, y) in map units, or None."""
        for node_id, (sx, sy, sw, sh) in self.console_rects.items():
            if sx <= x <= sx + sw and sy <= y <= sy + sh:
                return node_id
        return None

    def start_at(self, x, y):
        """The agent box whose start button is at (x, y) in map units, or None."""
        for node_id, (sx, sy, sw, sh) in self.start_rects.items():
            if sx <= x <= sx + sw and sy <= y <= sy + sh:
                return node_id
        return None

    def toggle_pin(self, node_id):
        if node_id in self.pinned:
            self.pinned.remove(node_id)
        else:
            self.pinned.append(node_id)
        self.queue_draw()

    def focus(self):
        """The hovered box the lights follow; none while something is pinned."""
        return None if self.pinned else self.hover

    def set_hover(self, node_id):
        if node_id is None:
            self.hot_icon = None
        if node_id == self.hover:
            return
        self.hover = node_id
        node = next((n for n in self.graph.nodes if n.id == node_id), None) if self.graph else None
        tip = " · ".join(x for x in (node.label, node.detail) if x) if node else None
        pick = self.model_pick(node_id) if node is not None else None
        if pick is not None:                      # with an agent selected: this model can be its model
            agent = next((n.label for n in self.graph.nodes if n.id == pick[0]), "")
            tip += "\n" + self.pick_tip.format(agent)
        self.set_tooltip_text(tip)
        self.queue_draw()

    def lit(self):
        """Nodes and edges joined to the hovered node (none while something is pinned)."""
        if self.focus() is None or self.graph is None:
            return None, None
        return self.related(self.focus())

    def related(self, start: str):
        """The node, what it is joined to, and for an agent also its providers' models."""
        nodes, edges = {start}, set()
        frontier = [start]
        # An agent's own model: on the provider serving it, only that model's line is lit.
        own = {e.target for e in self.graph.edges if e.kind == "default" and e.source == start}
        served = {(e.source, e.target) for e in self.graph.edges if e.kind == "serves"}
        for depth in range(2):
            following = []
            for node_id in frontier:
                for index, edge in enumerate(self.graph.edges):
                    if edge.kind == "default":
                        continue
                    if node_id in (edge.source, edge.target):
                        other = edge.target if edge.source == node_id else edge.source
                        # Second step only outwards from an agent: its provider's models.
                        if depth == 1 and not (edge.kind == "serves" and edge.source == node_id):
                            continue
                        if depth == 1 and other not in own and any((node_id, m) in served for m in own):
                            continue
                        edges.add(index)
                        if other not in nodes:
                            nodes.add(other)
                            following.append(other)
            frontier = following if start.startswith("agent:") else []
        if start.startswith("model:"):
            # A model: also the agents that use it, with their line to the provider that serves it,
            # so their whole path (and its light) stays lit.
            for edge in self.graph.edges:
                if edge.kind == "default" and edge.target == start:
                    for index, uses in enumerate(self.graph.edges):
                        if uses.kind == "uses" and uses.source == edge.source and uses.target in nodes:
                            edges.add(index)
                            nodes.add(edge.source)
        return nodes, edges

    # --- selection ------------------------------------------------------------------------

    def highlighted(self):
        """(node ids, edge indexes) to light: the hovered box's, else the
        selected and pinned boxes' together; (None, None) when nothing is picked."""
        if self.focus() is not None:
            return self.lit()
        picked = list(dict.fromkeys(self.selected + self.pinned))
        if not picked or self.graph is None:
            return None, None
        nodes, edges = set(), set()
        for node_id in picked:
            more_nodes, more_edges = self.related(node_id)
            nodes |= more_nodes
            edges |= more_edges
        return nodes, edges

    def node_at(self, x, y):
        for node_id, (bx, by, bw, bh) in self.boxes.items():
            if node_id in self.folded:
                continue
            if bx <= x <= bx + bw and by <= y <= by + bh:
                return node_id
        return None

    def on_click(self, gesture, _count, x, y):
        """Click: select this box only (again: none). Shift+click: add or remove it.
        A click on a box's pin pins or unpins it."""
        x, y = x / self.zoom, y / self.zoom
        column = self.status_at(x, y)
        if column is not None and self.on_status is not None:
            self.on_status(column)                    # the column's state: its list
            return
        column = self.summary_at(x, y)
        if column is not None and self.on_expand is not None:
            self.on_expand(column)
            return
        missing = next(((rect, item) for rect, item in self.missing_rects.values()
                        if rect[0] <= x <= rect[0] + rect[2] and rect[1] <= y <= rect[1] + rect[3]), None)
        if missing is not None and self.on_missing is not None:
            self.on_missing(missing[1], self.to_pixels(missing[0]))     # Install…, Add-on…, Switch off
            return
        added = next((add for entries in self.add_rects.values() for (ax, ay, aw, ah), add in entries
                      if ax <= x <= ax + aw and ay <= y <= ay + ah), None)
        if added is not None and self.on_add is not None:
            self.on_add(*added)                       # a card's + card
            return
        filtered = next((key for key, (fx, fy, fw, fh) in self.filter_rects.items()
                         if fx <= x <= fx + fw and fy <= y <= fy + fh), None)
        if filtered is not None and self.node_at(x, y) is None:
            self.toggle_used_only(filtered)           # the card's filter: only what is connected or pinned
            return
        if self.node_at(x, y) is None and self.card_header_at(x, y) is not None:
            # A click on a card's header folds or opens it (a drag moves it: the drag claims it).
            self.toggle_card(self.card_header_at(x, y))
            return
        info = next((node_id for node_id, (mx, my, mw, mh) in self.details_rects.items()
                     if mx <= x <= mx + mw and my <= y <= my + mh), None)
        if info is not None and self.on_details is not None:
            self.on_details(info)
            return
        used = next((node_id for node_id, (mx, my, mw, mh) in getattr(self, "used_rects", {}).items()
                     if mx <= x <= mx + mw and my <= y <= my + mh), None)
        if used is not None and self.on_used_in is not None:
            self.on_used_in(used.partition(":")[2])   # the Projects tab with this agent's chip
            return
        setup = next((node_id for node_id, (mx, my, mw, mh) in getattr(self, "setup_rects", {}).items()
                      if mx <= x <= mx + mw and my <= y <= my + mh), None)
        if setup is not None and self.on_setup is not None:
            self.on_setup(setup)
            return
        menu = next((node_id for node_id, (mx, my, mw, mh) in self.menu_rects.items()
                     if mx <= x <= mx + mw and my <= y <= my + mh), None)
        if menu is not None and self.on_context is not None:
            self.on_context(menu, self.to_pixels(self.menu_rects[menu]))     # its ⋮: the box's menu
            return
        pin = self.pin_at(x, y)
        if pin is not None:
            self.toggle_pin(pin)
            return
        stop = self.stop_at(x, y)
        if stop is not None and self.on_stop is not None:
            self.on_stop(stop)
            return
        moving = self.traffic_at(x, y)
        if moving is not None and self.on_traffic is not None:
            self.on_traffic(moving)
            return
        helped = self.subagents_at(x, y)
        if helped is not None and self.on_subagents is not None:
            self.on_subagents(helped)
            return
        halt = self.halt_at(x, y)
        if halt is not None and self.on_halt is not None:
            self.on_halt(halt, self.to_pixels(self.halt_rects[halt]))
            return
        console = self.console_at(x, y)
        if console is not None and self.on_console is not None:
            self.on_console(console, self.to_pixels(self.console_rects[console]))
            return
        start = self.start_at(x, y)
        if start is not None and self.on_start is not None:
            self.on_start(start)
            return
        hook = self.hook_at(x, y)
        if hook is not None:                   # a hook clicked: its line is picked (even over a box)
            if hook != self.selected_edge:
                self.selected_edge = hook
                self.queue_draw()
            return
        node_id = self.node_at(x, y)
        edge = self.edge_at(x, y) if node_id is None else None
        # A "!" clicked: its own line, even where other lines cross it.
        marker = min(((math.hypot(mx - x, my - y), key) for key, mx, my in self.marker_points
                      if not self.marker_hidden_at(key, x, y)), default=None)
        if node_id is None and marker is not None and marker[0] <= 10:
            edge = marker[1]
        if edge is not None or self.selected_edge is not None:
            self.selected_edge = None if edge == self.selected_edge else edge
            self.queue_draw()
            if edge is not None:
                failed = next((e for e in self.graph.edges if (e.source, e.target) == edge and e.failed), None)
                if failed is not None and self.on_failed_edge is not None:
                    self.on_failed_edge(edge, self.to_pixels((x - 4, y - 4, 8, 8)))
                return
        if node_id is None:
            return
        pick = self.model_pick(node_id)
        if pick is not None and self.on_pick_model is not None:
            self.on_pick_model(*pick)
            return
        adding = bool(gesture.get_current_event_state() & Gdk.ModifierType.SHIFT_MASK)
        if adding:
            if node_id in self.selected:
                self.selected.remove(node_id)
            else:
                if node_id.startswith("agent:"):
                    # One agent at a time: another one replaces it.
                    self.selected = [i for i in self.selected if not i.startswith("agent:")]
                self.selected.append(node_id)
        else:
            self.selected = [] if self.selected == [node_id] else [node_id]
        self.selection_changed()

    def model_pick(self, node_id):
        """(agent id, runtime id, model name) when node_id is a model of a local
        LLM the one selected agent is connected to; else None."""
        agents = [i for i in self.selected if i.startswith("agent:")]
        if self.graph is None or len(agents) != 1 or self.kind_of(node_id) != "model":
            return None
        return self.pick_for(agents[0], node_id)

    def pick_for(self, agent, node_id):
        """(agent id, provider id, model name) when node_id is a model of a provider (a local LLM or
        an online one) the agent is connected to; else None."""
        if self.graph is None or self.kind_of(node_id) != "model":
            return None
        node = next(n for n in self.graph.nodes if n.id == node_id)
        for edge in self.graph.edges:
            if edge.target == node_id and edge.kind == "serves" and edge.source.startswith(("runtime:", "cloud:")) \
                    and any(e.source == agent and e.target == edge.source and e.kind in ("uses", "available", "offer")
                            for e in self.graph.edges):
                return agent, edge.source, node.label
        return None

    @staticmethod
    def model_tints(graph) -> dict:
        """edge index -> colour name: where agents use different models of one local LLM, its lines
        to those models and the agents' lines to it are violet (EDGE_COLORS["models"]): it keeps
        several models loaded at once, or swaps them (model_slots). One model only: the usual lines."""
        index = {(e.source, e.target): i for i, e in enumerate(graph.edges)}
        nodes = {n.id: n for n in graph.nodes}
        tints = {}
        for runtime in (n.id for n in graph.nodes if n.kind == "runtime"):
            users = {}                               # model id -> agent ids
            for edge in graph.edges:
                if edge.kind == "default" and (runtime, edge.target) in index \
                        and graph.edges[index[(runtime, edge.target)]].kind == "serves" \
                        and not (edge.target in nodes and nodes[edge.target].status == "missing") \
                        and (edge.source, runtime) in index and graph.edges[index[(edge.source, runtime)]].kind == "uses":
                    users.setdefault(edge.target, []).append(edge.source)
            if len(users) < 2:
                continue
            for model, agents in users.items():
                tints[index[(runtime, model)]] = EDGE_COLORS["models"]
                for agent in agents:
                    tints[index[(agent, runtime)]] = EDGE_COLORS["models"]
        return tints

    @staticmethod
    def active_paths(graph) -> dict:
        """agent id -> {edge index}: agent → provider it uses → the model it uses."""
        index = {(e.source, e.target): i for i, e in enumerate(graph.edges)}
        paths = {}
        for edge in graph.edges:
            if edge.kind != "default":
                continue
            agent, model = edge.source, edge.target
            for (source, target), i in index.items():
                if source == agent and graph.edges[i].kind == "uses" and (target, model) in index:
                    paths.setdefault(agent, set()).update({i, index[(target, model)]})
        return paths

    def single_agent(self):
        """The one agent hovered, or the only agent selected; else None."""
        if self.focus() is not None:
            return self.focus() if self.focus().startswith("agent:") else None
        agents = [i for i in self.selected if i.startswith("agent:")]
        return agents[0] if len(agents) == 1 else None

    def active_now(self, lit_edges):
        """(edge indexes, model ids) of the active paths to draw bold: the hovered
        agent's, else the selected agents', else every agent's; never outside the lit lines.
        A pinned agent only keeps its lines lit: it does not hide the other agents' paths."""
        if self.focus() is not None and self.focus().startswith("agent:"):
            agents = [self.focus()]
        else:
            agents = [i for i in self.selected if i.startswith("agent:")] or list(self.active)
        edges = set().union(*(self.active.get(a, set()) for a in agents)) if agents else set()
        if lit_edges is not None:
            edges &= lit_edges
        models = {e.target for i, e in enumerate(self.graph.edges)
                  if e.kind == "default" and e.source in agents
                  and any(self.graph.edges[j].target == e.target for j in edges)}
        return edges, models

    def set_selected(self, ids):
        """Selection from outside (the other map, the cards): no callback."""
        ids = list(ids)
        if ids != self.selected:
            self.selected = ids
            self.relayout()

    def clear_selection(self) -> bool:
        if not self.selected:
            return False
        self.selected = []
        self.selection_changed()
        return True

    def selection_changed(self):
        self.fit_pending = True
        self.relayout()
        if self.on_selection is not None and self.graph is not None:
            by_id = {n.id: n for n in self.graph.nodes}
            self.on_selection([by_id[i] for i in self.selected if i in by_id])

    # --- flowing light on running agents' paths ------------------------------------------------

    def set_animate(self, mode):
        """"all": light on running agents' lines and on lines other programs use; "agents": only
        the agents'; "off" (or False): still lines."""
        self.animate = mode if mode in ANIMATION_MODES else "all" if mode is True else "off"
        self.queue_draw()           # the map works out the flowing paths again and tells the layer

    def animations_allowed(self) -> bool:
        """The setting, and the desktop's own "animations" switch (reduced motion)."""
        if self.animate == "off" or getattr(self, "activity_paused", False):
            return False
        settings = Gtk.Settings.get_default()
        return settings is None or bool(settings.get_property("gtk-enable-animations"))

    def running_agents(self) -> set:
        """The agents whose lines flow: running ones, and of those only the working ones once known."""
        running = {n.id for n in self.graph.nodes if n.kind == "agent" and n.status == "running"}
        if self.working is not None:
            running &= {f"agent:{command}" for command in self.working}
        return running

    def set_working(self, commands):
        working = set(commands)
        if working != self.working:
            self.working = working
            self.queue_draw()          # the flow follows on this drawing

    def set_usage_box(self, readings: dict, items=None, size=None):
        """{agent id: usage_box.Reading}, what the box shows and its text size in pt (None: as before)."""
        if items is not None:
            self.usage_items = tuple(i for i in usage_box.ITEMS if i in items)
        if size is not None:
            self.usage_size = size
        if readings != self.ub or items is not None or size is not None:
            self.ub = dict(readings)
            if self.flow_layer is not None:
                self.flow_layer.queue_draw()

    def line_color(self, edge) -> str:
        """The colour name an active line is drawn in (as in draw: a tint unless it is the one
        picked agent's own path)."""
        index = next((i for i, e in enumerate(self.graph.edges) if e is edge), None)
        if index is None or index in self.active.get(self.single_agent(), set()):
            return "accent"
        return self.tints.get(index) or "accent"

    UB_GAP = 3                   # px between the usage statistics box and its line
    UB_SPACE = 7                 # px between its parts

    def usage_glyphs(self, agent: str, edges, level: float, layout) -> list:
        """The agent's usage statistics box: its parts written along its line to the provider,
        centred on it and just above it, in the line's colour (the context in use yellow or red
        past the batteries' thresholds). [(character, x, y, angle in radians, width, height, rgba)]
        for the characters to draw; `layout` (a Pango layout) only measures them."""
        reading = self.ub.get(agent)
        if reading is None or not edges or edges[0].source != agent or level <= 0:
            return []
        parts = usage_box.parts(reading, self.usage_items)
        if not parts:
            return []
        edge = edges[0]
        line = self.line_color(edge)
        layout.set_font_description(self.usage_font())
        glyphs = []                  # (character, colour, width, height), a gap between parts
        for number, (text, colour) in enumerate(parts):
            if number:
                glyphs.append(("", "", self.UB_SPACE * self.usage_size / 7, 0))
            for char in text:
                layout.set_text(char, -1)
                width, height = (v / Pango.SCALE for v in layout.get_size())
                glyphs.append((char, line if colour == "line" else colour, width, height))
        total = sum(g[2] for g in glyphs)
        # The curve as a list of points with their distance along it.
        samples = [self.curve_point(edge, i / 64) for i in range(65)]
        lengths = [0.0]
        for (ax, ay), (bx, by) in zip(samples, samples[1:]):
            lengths.append(lengths[-1] + math.hypot(bx - ax, by - ay))
        if lengths[-1] < total + 20:
            return []                # too short a line for it
        at = (lengths[-1] - total) / 2

        def place(distance):
            i = max(1, min(len(lengths) - 1, next((k for k, d in enumerate(lengths) if d >= distance),
                                                    len(lengths) - 1)))
            (ax, ay), (bx, by) = samples[i - 1], samples[i]
            part = (distance - lengths[i - 1]) / max(1e-6, lengths[i] - lengths[i - 1])
            return ax + (bx - ax) * part, ay + (by - ay) * part, math.atan2(by - ay, bx - ax)

        placed = []
        for char, colour, width, height in glyphs:
            if char and not char.isspace():
                x, y, angle = place(at + width / 2)
                placed.append((char, x, y, angle, width, height, self.color(colour, level)))
            at += width
        return placed

    def usage_font(self):
        return Pango.FontDescription.from_string(f"Sans Bold {self.usage_size}")

    def helper_paths(self) -> list:
        """[(light id, [edge])]: the lights on an arrow from an agent to one it uses, and on the line to
        each subagent that works now."""
        paths = [(f"link:{u}>{v}", [graph_model.Edge(u, v, "agent-link")]) for u, v in self.drawn_agent_links()]
        working = {n.id for n in self.graph.nodes if n.kind == "subagent" and n.status == "running"}
        paths += [(f"sub:{e.target}", [e]) for e in self.graph.edges
                  if e.kind == "subagent" and e.target in working and e.source in self.boxes and e.target in self.boxes]
        return paths

    def set_mcp_busy(self, busy):
        """{(agent command, server name)}: the agent calls that MCP server right now; light runs
        along the line from the agent to the server, in the line's own colour."""
        busy = set(busy)
        if busy != self.mcp_busy:
            self.mcp_busy = busy
            self.queue_draw()

    def mcp_paths(self, drawn) -> list:
        """[("mcp:<agent>:<server>", [the line agent → server])] for set_mcp_busy."""
        paths = []
        for index, edge in enumerate(self.graph.edges):
            if index in drawn and edge.kind == "mcp" and not edge.failed \
                    and (edge.source.removeprefix("agent:"), edge.target.removeprefix("mcp:")) in self.mcp_busy:
                paths.append((f"mcp:{edge.source.removeprefix('agent:')}:{edge.target.removeprefix('mcp:')}", [edge]))
        return paths

    def set_outside(self, outside: dict):
        """{runtime id: {model id: label}}: a program that is not on the map (Video Trans, a script)
        is using that local LLM now: the line to the model is drawn bold in its own colour with light
        running along it, and the model box names the program when nothing else does."""
        outside = {rid: dict(models) for rid, models in outside.items() if models}
        if outside != self.outside:
            self.outside = outside
            self.queue_draw()

    def outside_edge(self, edge) -> bool:
        return edge.kind == "serves" and not edge.failed and edge.target in self.outside.get(edge.source, {})

    def outside_label(self, node_id: str) -> str:
        return next((models[node_id] for models in self.outside.values() if node_id in models), "")

    def outside_paths(self, drawn) -> list:
        """[("outside:<model id>", [the line local LLM → model])] for set_outside."""
        paths = []
        for index, edge in enumerate(self.graph.edges):
            if index in drawn and self.outside_edge(edge):
                paths.append((f"outside:{edge.target}", [edge]))
        return paths

    def flow_paths(self, active_edges, drawn, running_only: bool = True) -> list:
        """[(agent id, [edges agent → provider → model])] of the agents (the running ones, unless
        running_only is off) whose active path is drawn bold now. With the agents hidden (Show) the
        light runs on the part still drawn: provider → model."""
        agents = self.running_agents() if running_only else set(self.active)
        paths = []
        for agent in sorted(agents):
            edges = [self.graph.edges[i] for i in self.active.get(agent, ()) if i in active_edges]
            drawn_edges = [self.graph.edges[i] for i in self.active.get(agent, ())
                           if i in active_edges and i in drawn]
            first = [e for e in edges if e.source == agent]
            if not first:
                continue
            rest = [e for e in drawn_edges if e.source == first[0].target]
            path = [e for e in first[:1] if e in drawn_edges] + rest[:1]
            if path:
                paths.append((agent, path))
        return paths

    FLOW_PERIOD = 2.6            # seconds for a light to run the whole path
    FLOW_PULSES = 3              # lights on a path at a time
    FLOW_FADE = 0.3              # seconds to fade an agent's lights in or out (never on and off at once)
    FLOW_GRACE = 5.0             # seconds an agent's lights keep running after it stopped working (pauses
                                 # between tokens, a missed check), so they do not blink

    def flow_marks(self, paths, now: float, levels=None) -> list:
        """Comets running from the agent through the provider to the model: a bright head in a soft
        glow and a tail that tapers and fades along the line. As marks for FlowLayer to draw:
        ("line", x1, y1, x2, y2, width, rgba), ("glow", x, y, radius, light rgba, accent rgb, ends),
        ("dot", x, y, radius, rgba)."""
        tail, steps = 0.3, 22        # tail length (in segments) and the samples it is drawn with
        fg = self.color("fg")
        called = self.called_agents()
        marks = []
        for agent, edges in paths:
            level = 1.0 if levels is None else levels.get(agent, 0.0)
            if level <= 0:
                continue
            # An app outside the map: its own colour; an MCP server in use: its line's; an agent: the accent.
            accent = self.color("outside" if agent.startswith("outside:") else
                                EDGE_COLORS["mcp"] if agent.startswith("mcp:") else
                                "collab" if agent.startswith("link:") or agent in called else "accent")
            light = tuple(a + (f - a) * 0.6 for a, f in zip(accent[:3], fg[:3]))   # brighter than the line under it
            offset = (sum(map(ord, agent)) % 97) / 97          # agents do not pulse in step
            count = len(edges)
            if not count:
                continue
            for pulse in range(self.FLOW_PULSES):
                head = ((now / self.FLOW_PERIOD + offset + pulse / self.FLOW_PULSES) % 1.0) * count
                # Fade in at the agent and out at the model, so the comets do not pop.
                ends = max(0.0, min(1.0, head / 0.15, (count - head) / 0.15)) * level
                if ends <= 0:
                    continue
                points = []
                for step in range(steps + 1):
                    at = head - tail * step / steps
                    if at < 0:
                        break
                    edge = edges[min(int(at), count - 1)]
                    points.append(self.curve_point(edge, at - min(int(at), count - 1)))
                for i in range(len(points) - 1):             # the tail: thick and bright near the head
                    (ax, ay), (bx, by) = points[i], points[i + 1]
                    if math.hypot(ax - bx, ay - by) > 40:
                        continue             # the jump through the provider's box: no line across it
                    fade = 1 - i / steps
                    marks.append(("line", ax, ay, bx, by, 1.0 + 3.5 * fade, (*light, 0.9 * fade * fade * ends)))
                x, y = points[0]
                marks.append(("glow", x, y, 18, light, accent[:3], ends))
                if getattr(self, "three_d", False):          # a shaded sphere (map_3d), its catchlight last
                    marks += map_3d.sphere_marks(x, y, accent, ends)
                else:
                    marks.append(("dot", x, y, 3.2, self.color("fg", ends)))
        return marks

    def with_flow_layer(self) -> Gtk.Widget:
        """The map with its FlowLayer on top (put this into the page, not the map alone)."""
        overlay = Gtk.Overlay(child=self)
        self.flow_layer = FlowLayer(self)
        overlay.add_overlay(self.flow_layer)
        return overlay

    # --- drawing ------------------------------------------------------------------------------

    def color(self, name: str, alpha: float = 1.0):
        if name.startswith("#"):                       # a colour of Settings › Map (line_colors)
            return rgba(name, alpha)
        return rgba(self.colors.get(name, "#888888"), alpha)

    # Which line a colour of Settings › Map is for (Maprisma's mapLineKind), and its theme colours.
    LINE_KINDS = {"uses": "provider", "available": "provider", "default": "model", "live": "model",
                  "serves": "serves", "mcp": "mcp", "skills": "skills"}
    THEME_LINE_COLORS = {"primary": "accent", "secondary": "cyan", "tertiary": "magenta", "outline": "dim"}

    def edge_color(self, kind: str, loaded: bool = False) -> str:
        """A line's colour, as Maprisma's: the one set for its kind in Settings › Map (#rrggbb or
        theme:<name>), else the theme's accent; a model loaded without an agent stays light."""
        if loaded:
            return EDGE_COLORS["loaded"]
        chosen = self.line_colors.get(self.LINE_KINDS.get(kind, ""))
        if isinstance(chosen, str) and chosen.startswith("theme:"):
            return self.THEME_LINE_COLORS.get(chosen[6:], "accent")
        if isinstance(chosen, str) and len(chosen) == 7 and chosen.startswith("#"):
            return chosen
        return "muted" if kind == "offer" else "accent"

    def queue_draw(self):
        self.texture = None
        super().queue_draw()

    def do_snapshot(self, snapshot):
        """The map's drawing as a texture, drawn again only after queue_draw or a new size. As a Cairo
        drawing GTK painted it again on every frame of the lights over it (FlowLayer), on the CPU;
        the GPU keeps a texture."""
        width, height, scale = self.get_width(), self.get_height(), self.get_scale_factor()
        if width <= 0 or height <= 0:
            return
        # Keep layout, hit testing and the activity overlay in full canvas coordinates.
        # Only the visible rectangle is rasterized. Include fractional edge pixels.
        def span(axis, extent):
            if axis is None or not axis.get_page_size():
                return 0, extent
            start = math.floor(axis.get_value())
            end = math.ceil(axis.get_value() + axis.get_page_size())
            return start, max(1, min(extent, end) - start)

        horizontal = next((a for a in self.axes if a is not self.scroll_adjustment), None)
        x, w = span(horizontal, width)
        y, h = span(self.scroll_adjustment, height)
        key = width, height, scale, x, y, w, h
        if self.texture is None or self.texture[0] != key:
            pw, ph = crop_pixels(w, h, scale)
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, pw, ph)
            cr = cairo.Context(surface)
            cr.scale(pw / w, ph / h)
            cr.translate(-x, -y)
            self.on_draw(self, cr, width, height)
            self.texture = key, cairo_texture(surface)
        snapshot.append_texture(self.texture[1], Graphene.Rect().init(x, y, w, h))

    def on_draw(self, _area, cr, width, height):
        if self.graph is None:
            return
        zoom = self.zoom
        cr.scale(zoom, zoom)
        width, height = width / zoom, height / zoom
        node_w, _gap = self.layout(width, height)
        if abs(self.wanted_width() - self.get_content_width()) > 1:
            GLib.idle_add(self.relayout)
        if getattr(self, "fit_pending", False) and self.summaries and self.viewport_width() > 0:
            self.fit_pending = False
            GLib.idle_add(self.fit_width)
        if self.header_controls is not None:
            self.header_controls.schedule()
        lit_nodes, lit_edges = self.highlighted()
        # Hover and pins only fade the rest; a selection draws nothing but its own connections.
        only_lit = self.focus() is None and lit_edges is not None and bool(self.selected)
        layout = PangoCairo.create_layout(cr)
        pal = self.palette_3d()
        if pal is not None:
            self.stage.paint(cr, width, height, pal)
        self.sockets = []
        cables = []                  # 3D: the cables, painted with the cards (draw_3d)

        # Edges first, under the boxes; the active paths last, on top.
        active_edges, _active_models = self.active_now(lit_edges)
        order = [i for i in range(len(self.graph.edges)) if i not in active_edges] + sorted(active_edges)
        agent = self.single_agent()
        own_path = self.active.get(agent, set()) if agent else set()
        collab = self.collab_edges()
        markers = []                 # failed lines: a "!" on each, drawn over all lines
        dimmed = {n.id for n in self.graph.nodes if n.dim and n.kind == "subagent"}
        nodes_by_id = {n.id: n for n in self.graph.nodes}
        drawn = set()                # edge indexes drawn this time
        for index in order:
            edge = self.graph.edges[index]
            if edge.kind == "default" or edge.source not in self.boxes or edge.target not in self.boxes:
                continue
            if edge.kind == "offer" and (lit_edges is None or index not in lit_edges):
                continue                     # what an agent could switch to: only while it is in view
            if edge.kind == "serves" and edge.source.startswith("cloud:") and not edge.failed \
                    and not self.online_model_in_use(index, edge, nodes_by_id, active_edges):
                continue                     # available online models have no connection line until in use
            target_node = nodes_by_id.get(edge.target)
            missing_target = edge.kind == "serves" and not edge.failed \
                and target_node is not None and target_node.status == "missing"
            x1, y1, x2, y2 = self.edge_points(edge)
            bend = (x2 - x1) * 0.5
            picked = (edge.source, edge.target) == self.selected_edge
            alpha = 0.55
            if lit_edges is not None:
                # A selection grays the rest out (Maprisma: its lines at 20 %), hover and pins fade it more.
                alpha = 0.95 if index in lit_edges else 0.2 if only_lit else 0.08
            if picked:
                moving = self.link is not None and self.link.get("relink") and self.link["drawing"]
                alpha = 0.3 if moving else 1.0
            active = index in active_edges
            outside = not active and self.outside_edge(edge)
            loaded = not active and not outside and self.loaded_edge(edge)
            if (active or outside or loaded) and not picked and not (lit_edges is not None and index not in lit_edges):
                alpha = 1.0
            if edge.target in dimmed:
                alpha = min(alpha, 0.25)        # a subagent that finished: its line as dim as its box
            if edge.failed:
                # Failed (red) or with warnings (yellow), dotted, until it is removed by hand.
                line_rgba = self.color("red" if edge.failed == "error" else "yellow",
                                       max(alpha, 0.85) if not (lit_edges is not None and alpha < 0.5) else alpha)
                line_w = 3.2 if picked else 2.4
                cr.set_line_cap(cairo.LINE_CAP_ROUND)
                dash = [0.1, 5]
            elif missing_target:
                line_rgba = self.color("red", max(alpha, 0.85) if not (lit_edges is not None and alpha < 0.5) else alpha)
                line_w = 3.2 if picked else 2.4
                dash = [5, 4]
            else:
                # Loaded in its local LLM but no agent's: solid and light (EDGE_COLORS["loaded"]).
                # Agents on different models: violet; the one picked agent's own path stays in the accent;
                # an agent another one uses now: its path in the collaboration colour, as the arrow to it.
                tint = "collab" if active and index in collab else None if index in own_path else self.tints.get(index)
                line_rgba = self.color(tint or ("accent" if active else "outside" if outside
                                       else self.edge_color(edge.kind, loaded)),
                                       0.85 if loaded and alpha == 1.0 else alpha)
                line_w = (3.2 if picked else 2.8 if active or outside else 2.2 if loaded else
                          2.0 if lit_edges is not None and index in lit_edges else 1.4)
                # Dashed: set up but not in use (an agent's second provider).
                dash = [5, 4] if edge.kind == "available" else [1.5, 4] if edge.kind == "offer" else []

            def trace(cr, x1=x1, y1=y1, x2=x2, y2=y2, bend=bend):
                cr.move_to(x1, y1)
                cr.curve_to(x1 + bend, y1, x2 - bend, y2, x2, y2)
            if pal is not None:
                # A floating cable, painted later with its cards (draw_3d); faded ones lie flat (no
                # shadow, no sockets), as Maprisma's.
                part = lit_edges is None or index in lit_edges
                cables.append(map_3d.Cable(edge, (x1, y1, x1 + bend, y1, x2 - bend, y2, x2, y2), line_rgba,
                                           line_w, part, dash, bool(edge.failed),
                                           ((edge.source, (x1, y1)), (edge.target, (x2, y2))),
                                           part and line_rgba[3] > 0.3))
            else:
                cr.set_source_rgba(*line_rgba)
                cr.set_line_width(line_w)
                cr.set_dash(dash)
                trace(cr)
                cr.stroke()
            cr.set_dash([])
            drawn.add(index)
            cr.set_line_cap(cairo.LINE_CAP_BUTT)
            if edge.failed and not (only_lit and index not in lit_edges):
                markers.append(edge)

        if pal is None:
            self.draw_markers(cr, markers)
        else:
            self.marker_points = []          # draw_3d places the ones it shows
        allowed = self.animations_allowed() and self.link is None
        if self.flow_layer is not None:
            outside = self.outside_paths(drawn) if allowed and self.animate == "all" else []
            outside += self.mcp_paths(drawn) if allowed else []
            outside += self.helper_paths() if allowed else []
            paths = dict(self.flow_paths(active_edges, drawn, running_only=False)) if allowed else {}
            running = self.running_agents() if allowed else set()
            if self.working is not None:
                for agent in running.intersection(self.boxes):
                    paths.setdefault(agent, [])  # the pulse also works without a visible edge
            self.flow_layer.update(list(paths.items()) + outside, running | {key for key, _ in outside})

        self.pin_rects = {}
        self.start_rects = {}
        self.stop_rects = {}
        self.halt_rects = {}
        self.console_rects = {}
        self.battery_rects = {}
        self.traffic_rects = {}
        self.subagent_rects = {}
        self.cost_rects = {}
        self.menu_rects = {}
        self.filter_rects = {}
        self.details_rects = {}
        self.update_rects = {}
        self.used_rects = {}
        self.setup_rects = {}
        self.draw_summaries(cr, layout)

        if pal is not None:
            self.draw_3d(cr, layout, pal, cables, markers, lit_nodes)
        else:
            # Each card with its boxes, one card after the other: a card moved by hand lies over the others.
            z = {key: i for i, (key, *_rest) in enumerate(self.group_labels)}
            cards_drawn = set()
            for node in sorted(self.graph.nodes, key=lambda n: z.get(self.group_key(n), -1)):
                if node.id not in self.boxes:
                    continue
                key = self.group_key(node)
                if key not in cards_drawn:
                    cards_drawn.add(key)
                    self.draw_cards(cr, layout, key)
                    self.draw_add_card(cr, layout, key)
                if node.id in self.folded:
                    continue                       # its card is collapsed: only the header shows
                self.draw_node(cr, layout, node, lit_nodes)
        self.draw_agent_links(cr)                 # over the agents' card: an agent using another one
        self.draw_hooks(cr)                       # over the boxes: a hook is never half hidden
        self.draw_link(cr)

    def draw_node(self, cr, layout, node, lit_nodes):
        x, y, w, h = self.boxes[node.id]
        faded = lit_nodes is not None and node.id not in lit_nodes and node.id != getattr(self, "focused", None)
        alpha = 0.3 if faded else (0.55 if node.dim or node.status == "missing" else 1.0)   # Maprisma: 30 %
        self.draw_box(cr, layout, node, x, y, w, h, faded, alpha, lit_nodes)

    def card_layers(self) -> dict:
        """3D: card key -> its layer. The cards in their columns never overlap: one layer (0); each card
        moved by hand is a layer of its own over them, the latest moved on top."""
        moved = [key for key, *_rest in self.group_labels if key in self.cards]
        return {key: moved.index(key) + 1 if key in moved else 0 for key, *_rest in self.group_labels}

    def covering(self, point, own: int, upto: int, layers: dict) -> list:
        """The cards (with their plinths' walls) in layers above `own`, up to `upto`, over `point`."""
        return [shape for shape in self.cards_between(own, upto, layers) if map_3d.in_area(shape, *point)]

    def cards_between(self, own: int, upto: int, layers: dict) -> list:
        """The cards in layers above `own`, up to `upto`, each with its plinth's walls (card_outlines)."""
        return self.card_outlines(own, upto, layers)

    def draw_3d(self, cr, layout, pal, cables, markers, lit_nodes):
        """The 3D map's cards, cables and boxes, layer by layer (card_layers), as Maprisma paints them:
        the plinths, the cables over them, the boxes over the cables, then the sockets. A cable goes with
        the higher layer of its two ends. Where something painted before lies over it, it is hidden, as
        on the flat map: the column summaries, card headers (folded ones with the line's end), + and
        "not installed" rows, lower boxes and their walls (not where a cable plugs in), each only where
        no card painted since lies over it; and the stretch of a cable that starts under a card moved
        over its end is left out up to where it comes out from under that card. A failed line's "!"
        is clipped as its cable and takes clicks only where it shows."""
        layers = self.card_layers()
        card_of = {n.id: self.group_key(n) for n in self.graph.nodes if n.id in self.boxes}
        by_layer = {}                # layer -> {card key: [nodes]} in the cards' order
        z = {key: i for i, (key, *_rest) in enumerate(self.group_labels)}
        for node in sorted(self.graph.nodes, key=lambda n: z.get(self.group_key(n), -1)):
            if node.id in self.boxes:
                key = card_of[node.id]
                by_layer.setdefault(layers.get(key, 0), {}).setdefault(key, []).append(node)
        radius = self.radius + 2
        # (shape, its layer, its box or None): what lies over a cable painted later, unless a card
        # painted since lies over it. The column summaries (and their walls) under everything; the
        # folded headers (a pixel larger: no antialiased seam), open headers, + and "not installed"
        # rows of each layer's cards; the boxes and their walls as they are painted.
        hiding = []
        for column, (x, y, w, h) in self.summaries.items():
            depth = self.block_depths.get(("summary", column))
            hiding.append((map_3d.block_outline(x, y, w, h, depth) if depth else (x, y, w, h, radius), -1, None))

        def layer_of(node_id):
            return layers.get(card_of.get(node_id), 0)
        cable_layer = {id(c): max(layer_of(node_id) for node_id, _p in c.ends) for c in cables}
        placed = {id(edge): (t, mx, my) for edge, t, mx, my in self.place_markers(markers)}
        self.marker_points = []      # rebuilt every drawing: only the markers shown now take clicks
        self.marker_holes = {}       # (source, target) -> what hides parts of its "!" (clicks there miss it)
        shown_markers = []           # (edge, x, y, layer, holes)
        taken = {key: spot[1:] for key, spot in placed.items()}   # where each "!" is or is meant to be
        for layer in sorted(set(by_layer) | set(cable_layer.values())):
            cards = by_layer.get(layer, {})
            for key in cards:
                self.draw_cards(cr, layout, key)
                self.draw_add_card(cr, layout, key)
            for key, (x, y, w, h), *_rest in self.group_labels:
                if layers.get(key, 0) != layer or key not in cards:
                    continue
                if key in self.collapsed:
                    # Its header and its plinth's walls (lifted while dragged), a pixel larger: no seam.
                    hiding.append((self.card_outline(key, x - 1, y - 1, w + 2, h + 2), layer, None))
                    continue
                hiding.append((map_3d.top_rounded(x, y, w, CARD_HEAD, radius), layer, None))
                rows = [rect for rect, item in self.missing_rects.values() if item in self.missing.get(key, [])]
                if key in self.add_rects:
                    rows.extend(rect for rect, _add in self.add_rects[key])
                hiding += [((*rect, self.radius), layer, None) for rect in rows]
            mine = []                # (cable, from t, to t) of this layer, the part to paint
            under_ends = {}          # cable -> the cards over its ends (its caps stay under them too)
            for cable in (c for c in cables if cable_layer[id(c)] == layer):
                ends = [self.covering(point, layer_of(node_id), layer, layers) for node_id, point in cable.ends]
                t0, t1 = map_3d.uncovered_span(cable.points, ends[0], ends[1])
                if t0 < t1:
                    mine.append((cable, t0, t1))
                    # A card over one end only: its caps and dots stay under it too (trimming leaves a cap).
                    (_a, start), (_b, end) = cable.ends
                    under_ends[id(cable)] = ([c for c in ends[0] if not map_3d.in_area(c, *end)]
                                             + [c for c in ends[1] if not map_3d.in_area(c, *start)])
            if mine:
                # Where a cable plugs into a lower box, its wall does not hide it (the socket is on it).
                plugs = {}
                for cable, t0, t1 in mine:
                    for (node_id, (px, py)), t in zip(cable.ends, (t0, t1)):
                        if t in (0.0, 1.0) and node_id in self.boxes:
                            bx, _by, bw, _bh = self.boxes[node_id]
                            side = 1 if px >= bx + bw / 2 else -1
                            reach = cable.width / 2 + 1.5
                            plugs.setdefault(node_id, []).append(
                                (px if side > 0 else px - 10, py - reach, 10, 2 * reach))
                bounds = map_3d.bounds_of([c.points for c, _t0, _t1 in mine], 12)
                holes = [(shape, self.cards_between(own, layer, layers) + plugs.get(node_id, []))
                         for shape, own, node_id in hiding if own <= layer and map_3d.overlaps(shape, bounds)]
                cr.save()
                map_3d.clip_hidden(cr, holes)
                for cable, t0, t1 in mine:
                    points = map_3d.sub_bezier(cable.points, t0, t1)

                    def trace(cr, p=points):
                        cr.move_to(p[0], p[1])
                        cr.curve_to(*p[2:])
                    if under_ends[id(cable)]:
                        cr.save()
                        map_3d.clip_hidden(cr, [(shape, []) for shape in under_ends[id(cable)]])
                    cr.set_line_cap(cairo.LINE_CAP_ROUND if cable.failed else cairo.LINE_CAP_BUTT)
                    map_3d.paint_cable(cr, trace, cable.rgba, cable.width, pal, shadow=cable.shadow,
                                       dash=cable.dash)
                    if under_ends[id(cable)]:
                        cr.restore()
                cr.set_line_cap(cairo.LINE_CAP_BUTT)
                for cable, t0, t1 in mine:   # the "!" where its cable shows, clipped as it, under the boxes
                    spot = placed.get(id(cable.edge))
                    if spot is None:
                        continue
                    # As its cable: the layer's holes and a card lying over one of its ends.
                    own = holes + [(shape, []) for shape in under_ends[id(cable)]]
                    if not (t0 <= spot[0] <= t1 and not map_3d.point_hidden(own, *spot[1:])):
                        spot = self.marker_elsewhere(cable.edge, t0, t1, own,
                                                     [xy for key, xy in taken.items() if key != id(cable.edge)])
                        if spot is not None:
                            taken[id(cable.edge)] = spot[1:]
                        else:
                            taken.pop(id(cable.edge), None)
                    if spot is not None:
                        if under_ends[id(cable)]:
                            cr.save()
                            map_3d.clip_hidden(cr, [(shape, []) for shape in under_ends[id(cable)]])
                        self.paint_marker(cr, cable.edge, *spot[1:])
                        if under_ends[id(cable)]:
                            cr.restore()
                        shown_markers.append((cable.edge, *spot[1:], layer, own))
                cr.restore()
                cr.set_line_cap(cairo.LINE_CAP_BUTT)
            for nodes in cards.values():
                for node in nodes:
                    if node.id in self.folded:
                        continue           # its card is collapsed: only the header shows
                    self.draw_node(cr, layout, node, lit_nodes)
                    x, y, w, h = self.boxes[node.id]
                    depth = self.block_depths.get(node.id)
                    hiding.append((map_3d.block_outline(x, y, w, h, depth) if depth else (x, y, w, h, self.radius),
                                   layer, node.id))   # its face and walls (not where a cable plugs in)
            for cable, t0, t1 in mine:       # where each cable plugs into a box, unless a card lies over it
                if not cable.sockets:
                    continue
                for (node_id, point), t in zip(cable.ends, (t0, t1)):
                    if node_id in self.folded or t not in (0.0, 1.0):
                        continue
                    # A card stacked since over its box may still lie over part of the disc: cut it away.
                    over = [(shape, []) for shape in self.card_outlines(layer_of(node_id), layer, layers, 1)
                            if map_3d.overlaps(shape, (point[0] - 6, point[1] - 6, point[0] + 7, point[1] + 8))]
                    if over:
                        cr.save()
                        map_3d.clip_hidden(cr, over)
                    map_3d.paint_socket(cr, *point, cable.rgba, pal)
                    if over:
                        cr.restore()
                    self.sockets.append((*point, cable.rgba, layer_of(node_id)))
        cr.set_line_cap(cairo.LINE_CAP_BUTT)
        top = max(layers.values(), default=0)
        for edge, mx, my, layer, holes in shown_markers:   # a card moved over a "!" later hides it too
            hidden = holes + [(shape, []) for shape in self.card_outlines(layer, top, layers)]
            if not all(map_3d.point_hidden(hidden, *xy) for xy in self.MARKER_DISC_POINTS(mx, my)):
                # some of its painted disc shows: clicks there
                self.marker_points.append(((edge.source, edge.target), mx, my))
                self.marker_holes[(edge.source, edge.target)] = hidden

    MARKER_REACH = 8.4           # a "!" as painted: radius 7.5 and half its 1.8 px ring

    @classmethod
    def MARKER_DISC_POINTS(cls, mx, my) -> list:
        """Points covering a painted "!" (every 1.2 px across its disc, and its rim)."""
        reach, step = cls.MARKER_REACH, 1.2
        count = int(reach / step)
        points = [(mx + i * step, my + j * step) for i in range(-count, count + 1) for j in range(-count, count + 1)
                  if math.hypot(i * step, j * step) <= reach]
        return points + [(mx + reach * math.cos(a * math.pi / 16), my + reach * math.sin(a * math.pi / 16))
                         for a in range(32)]

    def card_outline(self, key, x, y, w, h):
        """A card with its plinth's walls as one polygon: folded or open depth, lifted while dragged."""
        moving = self.link.get("card") if self.link and self.link.get("drawing") else None
        if not getattr(self, "three_d_group_cards", True):
            return x, y, w, h, self.radius + 2
        dx, dy = map_3d.CARD_DEPTH_FOLDED if key in self.collapsed else map_3d.CARD_DEPTH
        if key == moving:
            dx, dy = dx + 1.5, dy + 2.0
        return map_3d.block_outline(x, y, w, h, (dx, dy))

    def card_outlines(self, own: int, upto: int, layers: dict, grow: float = 0) -> list:
        """The cards in layers above `own`, up to `upto`, each with its plinth's walls as one polygon
        (`grow` px larger: no antialiased seam)."""
        return [self.card_outline(key, x - grow, y - grow, w + 2 * grow, h + 2 * grow)
                for key, (x, y, w, h), *_rest in self.group_labels if own < layers.get(key, 0) <= upto]

    def marker_hidden_at(self, key, x, y) -> bool:
        """3D: whether the "!" of this line is hidden at (x, y) (a box, header or card lies over it there)."""
        holes = getattr(self, "marker_holes", {}).get(key) if self.three_d else None
        return bool(holes) and map_3d.point_hidden(holes, x, y)

    def marker_elsewhere(self, edge, t0, t1, holes, others):
        """(t, x, y): another place for a "!" whose own place is hidden, on the part of its line that
        shows, 18 px from the other markers (as place_markers keeps them), else the one furthest from
        them; None when none of its places shows."""
        spots = [(t, *self.curve_point(edge, t)) for t in self.MARKER_PLACES if t0 <= t <= t1]
        spots = [spot for spot in spots if not map_3d.point_hidden(holes, *spot[1:])]
        if not spots:
            return None

        def room(spot):
            return min((math.hypot(spot[1] - x, spot[2] - y) for x, y in others), default=math.inf)
        return next((spot for spot in spots if room(spot) >= 18), max(spots, key=room))

    def draw_box(self, cr, layout, node, x, y, w, h, faded, alpha, lit_nodes):
        """A box as Maprisma's (map_editor.dart): a card, filled in the accent colour while it runs,
        framed 3 px while selected. Top row: its icon, its name, then an update (↑ version), its battery
        or cost, a model's state and ⋮ (its menu). Middle row: its detail. Bottom row: its controls
        (start or stop, an outside instance's stop, its console, subagents, traffic); the pin at the
        bottom right."""
        selected = node.id in self.selected
        running = node.status == "running"
        missing = node.status == "missing"
        dim_factor = 0.4 if faded else 1.0
        joined = lit_nodes is not None and node.id in lit_nodes
        focused = node.id == getattr(self, "focused", None)
        framed = node.id == self.hover or selected or joined or focused
        tint = ("accent", 0.22 * dim_factor) if running else ("fg", (0.07 if node.kind == "agent" else 0.045) * dim_factor)
        pal = self.palette_3d() if getattr(self, "three_d_cards", True) else None
        recessed = map_3d.recessed(faded and not focused, node.dim or missing, joined or node.id == self.hover or selected
                                   or focused)
        elevated = (node.id == self.hover or selected or running or focused) and not recessed
        if pal is not None:
            # A solid block, tiered by column, lifted while hovered, selected or running; pressed nearly
            # flat when faded, or dimmed of itself and not lit (Maprisma's map_editor).
            face = map_3d.mix(pal.bg, self.color(tint[0])[:3], tint[1])
            depth = self.block_depths[node.id] = map_3d.block_depth(node.column, elevated, recessed)
            map_3d.paint_block_back(cr, x, y, w, h, self.radius, face, depth, pal,
                                    accent=pal.accent if framed or running else None,
                                    elevated=elevated, dimmed=recessed)
        self.rounded(cr, x, y, w, h, self.radius)
        cr.set_source_rgba(*self.color("bg", 1.0))
        cr.fill_preserve()
        cr.set_source_rgba(*self.color(*tint))
        if pal is not None:
            cr.fill()
            map_3d.paint_block_front(cr, x, y, w, h, self.radius, pal, elevated=elevated, dimmed=recessed)
            self.rounded(cr, x, y, w, h, self.radius)
        else:
            cr.fill_preserve()
        border = "accent" if framed or running else "red" if missing else "fg"
        cr.set_source_rgba(*self.color(border, (0.9 if framed else 0.75 if missing else 0.6 if running else 0.16)
                                       * (0.3 if faded else 1)))
        cr.set_line_width(3 if selected or focused else 2 if framed else 1.4 if missing else 1.2 if running else 1)
        if missing and not (selected or focused):
            cr.set_dash([4, 3])
        cr.stroke()
        cr.set_dash([])
        if focused:
            self.draw_pulse(cr, x, y, w, h)
        use = self.runtime_use(node)
        outside = node.kind == "model" and bool(self.outside_label(node.id))
        # Top row.
        row, row_h = y + 6, 18
        icon = 16
        self.draw_small_icon(cr, layout, node, x + 8, row + (row_h - icon) / 2, icon, faded, alpha, use)
        right = x + w - 5
        self.menu_rects[node.id] = (right - 16, row, 16, row_h)
        icon_background(self, cr, "menu_rects", node.id)
        cr.set_source_rgba(*self.color("fg", (1.0 if node.id == self.hover else 0.7) * dim_factor))
        for dot in range(3):
            cr.new_path()
            cr.arc(right - 8, row + row_h / 2 - 4 + dot * 4, 1.3, 0, 2 * math.pi)
            cr.fill()
        right -= 18
        if node.id in self.batteries:
            right -= self.draw_battery(cr, node.id, right, row, row_h, faded)
        elif node.id in self.costs:
            right -= self.draw_cost(cr, layout, node.id, right, row, row_h, faded)
        if node.id in self.updates:
            right -= self.draw_update_badge(cr, layout, node.id, right, row, row_h, faded)
        if node.kind == "agent" and getattr(self, "used_in", {}).get(node.id.partition(":")[2]):
            right -= self.draw_used_in(cr, layout, node.id, right, row, row_h, faded)
        if node.kind == "model" and use is not None:
            state = self.model_state(node, use)
            if state:
                # Loaded (green), loading (yellow), asleep (a grey ring: listed, GPU memory free).
                cx, cy = right - 6, row + row_h / 2
                cr.new_path()
                if state == "sleeping":
                    cr.set_source_rgba(*self.color("muted", 0.35 if faded else 1.0))
                    cr.set_line_width(1.5)
                    cr.arc(cx, cy, 3.5, 0, 2 * math.pi)
                    cr.stroke()
                else:
                    cr.set_source_rgba(*self.color("outside" if outside else "green" if state == "loaded" else "yellow",
                                                   0.35 if faded else 1.0))
                    cr.arc(cx, cy, 4, 0, 2 * math.pi)
                    cr.fill()
                right -= 14
        text_x = x + 8 + icon + 6
        layout.set_width(int(max(10, right - 4 - text_x) * Pango.SCALE))
        layout.set_ellipsize(Pango.EllipsizeMode.END)
        layout.set_font_description(Pango.FontDescription.from_string("Sans Bold 9"))
        layout.set_text(node.label, -1)
        cr.set_source_rgba(*self.color("fg", alpha))
        cr.move_to(text_x, row + (row_h - layout.get_pixel_size()[1]) / 2)
        PangoCairo.show_layout(cr, layout)
        # Middle row: the detail (a local LLM's GPU memory too: Maprisma has no GPU card).
        detail = node.detail or (self.outside_label(node.id) if node.kind == "model" else "")
        if node.kind == "runtime" and use is not None and use.vram >= 64 * 1024 ** 2:
            detail = " · ".join(filter(None, [detail, f"{use.vram / 1024 ** 3:.1f} GB GPU"]))
        if detail:
            layout.set_width(int((w - 16) * Pango.SCALE))
            layout.set_font_description(Pango.FontDescription.from_string("Sans 8"))
            layout.set_text(detail, -1)
            cr.set_source_rgba(*self.color("red" if missing else "outside" if outside and not node.detail else "dim",
                                           max(alpha, 0.85) if missing and not faded else alpha))
            cr.move_to(x + 8, y + 26)
            PangoCairo.show_layout(cr, layout)
        layout.set_width(-1)
        # Bottom row: the controls, from the left; the pin at the right. First ⓘ (its details), as Maprisma's.
        row, row_h = y + h - 24, 20
        cx = x + 8
        if self.has_details is not None and self.has_details(node.id):
            r = 6.5
            dx, dy = cx + r, row + row_h / 2
            self.details_rects[node.id] = (cx - 2, row, 2 * r + 4, row_h)
            icon_background(self, cr, "details_rects", node.id)
            cr.set_source_rgba(*self.color("fg", (1.0 if node.id == self.hover else 0.65) * dim_factor))
            cr.set_line_width(1.2)
            cr.new_path()                  # the text's position is not joined to the circle
            cr.arc(dx, dy, r, 0, 2 * math.pi)
            cr.stroke()
            cr.rectangle(dx - 0.7, dy - 1, 1.4, 4.5)
            cr.fill()
            cr.new_path()
            cr.arc(dx, dy - 3.2, 0.9, 0, 2 * math.pi)
            cr.fill()
            cx += 2 * r + 8
        if node.kind == "agent" and self.start_state is not None:
            if self.start_state(node.id):
                outside_n = self.outside_count(node.id) if self.outside_count is not None else 0
                cx += self.draw_start(cr, layout, node.id, x, row, w, row_h, faded,
                                      right=cx + START_W + (START_W + 4 if outside_n else 0))
            cx += self.draw_console(cr, layout, node.id, cx + START_W, row, row_h, faded)
            if node.id in self.subagents:
                cx += self.draw_subagents(cr, node.id, cx + 19, row, row_h, faded)
            if node.id in self.traffic:
                cx += self.draw_traffic(cr, node.id, cx + 19, row, row_h, faded)
        elif node.kind == "runtime" and getattr(self, "can_setup", None) is not None and self.can_setup(node.id):
            cx += self.draw_setup(cr, node.id, cx, row, row_h, faded)
        if node.kind == "runtime" and self.on_stop is not None and use is not None and use.running \
                and use.vram >= STOP_VRAM:
            sy = row + (row_h - START_W) / 2
            self.stop_rects[node.id] = (cx, sy, START_W, START_W)
            icon_background(self, cr, "stop_rects", node.id)
            self.draw_square_button(cr, layout, cx, sy, STOP, "red", True, node.id == self.hover, faded)
        self.draw_pin(cr, layout, node.id, x, y + h - PIN_W - 6, w - 4, faded)

    def draw_pulse(self, cr, x, y, w, h):
        """A ring around the marked box that grows and fades, about once a second (Show on map)."""
        phase = ((time.monotonic() - self.focus_began) % 1.2) / 1.2
        spread = 2 + 7 * phase
        cr.save()
        cr.new_path()
        self.rounded(cr, x - spread, y - spread, w + 2 * spread, h + 2 * spread, self.radius + spread)
        cr.set_source_rgba(*self.color("accent", 0.75 * (1 - phase)))
        cr.set_line_width(2.5)
        cr.stroke()
        cr.restore()

    def draw_used_in(self, cr, layout, node_id, right, y, h, faded) -> int:
        """The "Used in N projects" badge ending at `right`: a folder and the number (task 091)."""
        count = self.used_in[node_id.partition(":")[2]]
        layout.set_width(-1)
        layout.set_ellipsize(Pango.EllipsizeMode.NONE)
        layout.set_font_description(Pango.FontDescription.from_string("Sans 7.5"))
        layout.set_text(str(count), -1)
        tw, th = layout.get_pixel_size()
        fw, fh = 12, 9
        tx = right - tw - 4
        fx, fy = tx - fw - 2, y + (h - fh) / 2
        self.used_rects[node_id] = (fx - 3, y, fw + tw + 9, h)
        hot = node_id == self.hover
        cr.set_source_rgba(*self.color("fg", (0.95 if hot else 0.7) * (0.4 if faded else 1.0)))
        cr.set_line_width(1.2)
        cr.new_path()
        cr.move_to(fx, fy + 1)                  # a folder: its tab at the top left
        cr.line_to(fx + 4, fy + 1)
        cr.line_to(fx + 5.5, fy + 2.5)
        cr.line_to(fx + fw, fy + 2.5)
        cr.line_to(fx + fw, fy + fh)
        cr.line_to(fx, fy + fh)
        cr.close_path()
        cr.stroke()
        cr.move_to(tx, y + (h - th) / 2)
        PangoCairo.show_layout(cr, layout)
        return fw + tw + 10

    def draw_setup(self, cr, node_id, cx, row, row_h, faded) -> int:
        """A local LLM's speed symbol (its Setup: Configure for this PC, Maprisma task 093)."""
        r = 6.5
        gx, gy = cx + r, row + row_h / 2 + 2
        self.setup_rects[node_id] = (cx - 2, row, 2 * r + 4, row_h)
        icon_background(self, cr, "setup_rects", node_id)
        cr.set_source_rgba(*self.color("fg", (1.0 if node_id == self.hover else 0.65) * (0.4 if faded else 1.0)))
        cr.set_line_width(1.3)
        cr.new_path()
        cr.arc(gx, gy, r, math.pi, 2 * math.pi)        # the dial
        cr.stroke()
        cr.new_path()
        cr.move_to(gx, gy)                             # the needle, towards fast
        cr.line_to(gx + r * 0.6, gy - r * 0.6)
        cr.stroke()
        cr.new_path()
        cr.arc(gx, gy, 1.3, 0, 2 * math.pi)
        cr.fill()
        return 2 * r + 8

    def draw_small_icon(self, cr, layout, node, ix, iy, size, faded, alpha, use):
        """The kind's or agent's icon before the name (Uwe, 2026-11-11: Maprisma's box with a small icon in
        place of its drag handle), in the colour of the kind's lines; a stopped local LLM's in yellow."""
        tone = TILE_TONES.get(node.kind, "accent")
        if node.status == "missing":
            tone = "red"
        elif node.status in ("stopped", "noserver"):
            tone = "yellow"
        text, font = self.tile_glyph(node)
        colour = self.color(tone if tone != "muted" else "fg", alpha)
        if self.draw_icon(cr, text, font, ix, iy, size, colour):
            return
        family = "omarchy" if font == "omarchy" else "JetBrainsMono Nerd Font, Symbols Nerd Font"
        layout.set_font_description(Pango.FontDescription.from_string(f"{family} 10"))
        layout.set_width(-1)
        layout.set_text(text, -1)
        glyph_w, glyph_h = layout.get_pixel_size()
        cr.set_source_rgba(*colour)
        cr.move_to(ix + (size - glyph_w) / 2, iy + (size - glyph_h) / 2)
        PangoCairo.show_layout(cr, layout)

    def set_updates(self, updates: dict):
        """{node id: newer version}: the boxes' ↑ version (Maprisma task 068)."""
        if updates != self.updates:
            self.updates = dict(updates)
            self.queue_draw()

    def draw_update_badge(self, cr, layout, node_id, right, y, h, faded) -> int:
        """↑ version ending at `right`, the arrow yellow (an update is waiting; its menu has it)."""
        layout.set_width(-1)
        layout.set_ellipsize(Pango.EllipsizeMode.NONE)
        layout.set_font_description(Pango.FontDescription.from_string("Sans Bold 7.5"))
        layout.set_text(self.updates[node_id], -1)
        tw, th = layout.get_pixel_size()
        tx, ty = right - tw - 4, y + (h - th) / 2
        self.update_rects[node_id] = (tx - 12, ty - 2, tw + 14, th + 4)
        cr.set_source_rgba(*self.color("yellow", 0.4 if faded else 1.0))
        ax, ay = tx - 7, y + h / 2
        cr.set_line_width(1.5)
        cr.move_to(ax, ay + 4)
        cr.line_to(ax, ay - 4)
        cr.move_to(ax - 3, ay - 1)
        cr.line_to(ax, ay - 4)
        cr.line_to(ax + 3, ay - 1)
        cr.stroke()
        cr.set_source_rgba(*self.color("fg", 0.4 if faded else 0.9))
        cr.move_to(tx, ty)
        PangoCairo.show_layout(cr, layout)
        return tw + 16

    CARD_KINDS = {"agents": "agent", "agents-local": "agent", "online": "cloud", "local": "runtime", "mcp": "mcp", "mcp-online": "mcp",
                  "skills": "skills",
                  "subagents": "subagent"}

    def draw_cards(self, cr, layout, only=None):
        """A card under each group of boxes: a light panel, and a header with the kind's icon in its
        line colour, the title (a model folder's card also names the folder), the number of boxes
        and a grip (drag the header to move the card)."""
        moving = self.link.get("card") if self.link and self.link.get("drawing") else None
        for key, (x, y, w, h), title, detail, count, kind in self.group_labels:
            if only is not None and key != only:
                continue
            lifted = key == moving
            folded = key in self.collapsed
            if self.three_d and getattr(self, "three_d_group_cards", True):
                # A raised plinth (map_3d.paint_card): walls, a shadow, its tray when open.
                map_3d.paint_card(cr, x, y, w, h, self.radius + 2, self.palette_3d(), folded, lifted)
            self.rounded(cr, x, y, w, h, self.radius + 2)
            if self.three_d and getattr(self, "three_d_group_cards", True):                                    # its face, tray and rim are the plinth's
                if lifted:
                    cr.set_source_rgba(*self.color("accent", 0.7))
                    cr.set_line_width(1.5)
                    cr.stroke()
                cr.new_path()
            else:
                cr.set_source_rgba(*self.color("bg", 1.0))       # opaque: a card over another hides it
                cr.fill_preserve()
                cr.set_source_rgba(*self.color("fg", 0.045 if lifted else 0.03))
                if lifted:                                      # no frame, only while it is dragged
                    cr.fill_preserve()
                    cr.set_source_rgba(*self.color("accent", 0.7))
                    cr.set_line_width(1.5)
                    cr.stroke()
                else:
                    cr.fill()
            # The header band: a little stronger, with a line under it (a collapsed card is only this).
            if folded:
                self.rounded(cr, x, y, w, CARD_HEAD, self.radius + 2)
            else:
                self.rounded_top(cr, x, y, w, CARD_HEAD, self.radius + 2)
            cr.set_source_rgba(*self.color("fg", 0.05))
            cr.fill()
            if not folded:
                cr.set_source_rgba(*self.color("fg", 0.10))
                cr.set_line_width(1)
                cr.move_to(x + 1, y + CARD_HEAD + 0.5)
                cr.line_to(x + w - 1, y + CARD_HEAD + 0.5)
                cr.stroke()
            # As Maprisma's card header: the chevron at the left (▾ open, ▸ folded; a click on the header
            # switches), the title, the number of boxes, the filter at the right.
            self.draw_chevron(cr, x + 12, y + CARD_HEAD / 2, folded)
            gx = x + 24
            fx = x + w - 20
            if key != "models-local":
                self.filter_rects[key] = (fx - 4, y, 20, CARD_HEAD)
                on = key in self.used_only
                cr.set_source_rgba(*self.color("accent" if on else "dim", 0.95))
                cr.new_path()
                fy = y + CARD_HEAD / 2 - 5
                cr.move_to(fx, fy)
                cr.line_to(fx + 11, fy)
                cr.line_to(fx + 7, fy + 5)
                cr.line_to(fx + 7, fy + 10)
                cr.line_to(fx + 4, fy + 9)
                cr.line_to(fx + 4, fy + 5)
                cr.close_path()
                cr.fill() if on else (cr.set_line_width(1.1), cr.stroke())
            missing_n = getattr(self, "group_missing", {}).get(key, 0)
            badge = f"{count} · " + _("{0} missing").format(missing_n) if missing_n else str(count)
            layout.set_width(-1)
            layout.set_font_description(Pango.FontDescription.from_string("Sans Bold 8"))
            layout.set_text(badge, -1)
            cw, ch = layout.get_pixel_size()
            bx = (x + w - 10 if key == "models-local" else fx - 10) - cw - 8
            self.rounded(cr, bx, y + (CARD_HEAD - ch - 2) / 2, cw + 8, ch + 2, (ch + 2) / 2)
            cr.set_source_rgba(*self.color("red", 0.18) if missing_n else self.color("fg", 0.10))
            cr.fill()
            cr.set_source_rgba(*self.color("red", 0.95) if missing_n else self.color("dim"))
            cr.move_to(bx + 4, y + (CARD_HEAD - ch) / 2)
            PangoCairo.show_layout(cr, layout)
            room = bx - 8 - gx
            layout.set_font_description(Pango.FontDescription.from_string("Sans Bold 9"))
            layout.set_text(title, -1)
            layout.set_width(int(room * Pango.SCALE))
            layout.set_ellipsize(Pango.EllipsizeMode.END)
            tw, th = layout.get_pixel_size()
            cr.set_source_rgba(*self.color("accent" if lifted else "fg", 0.95))
            cr.move_to(gx, y + (CARD_HEAD - th) / 2)
            PangoCairo.show_layout(cr, layout)
            if detail and room - tw > 30:
                layout.set_font_description(Pango.FontDescription.from_string("Sans 8"))
                layout.set_text(detail, -1)
                layout.set_width(int((room - tw - 8) * Pango.SCALE))
                layout.set_ellipsize(Pango.EllipsizeMode.START)
                cr.set_source_rgba(*self.color("dim"))
                cr.move_to(gx + tw + 8, y + (CARD_HEAD - layout.get_pixel_size()[1]) / 2)
                PangoCairo.show_layout(cr, layout)
            layout.set_ellipsize(Pango.EllipsizeMode.END)
        layout.set_width(-1)

    def draw_missing(self, cr, layout, key):
        """A card's programs that are switched on but not installed: a dashed row each, its name, "Not
        installed" and ⋮ (Install…, Add-on…, Switch off)."""
        for (x, y, w, h), item in [v for v in self.missing_rects.values() if v[1] in self.missing.get(key, [])]:
            self.rounded(cr, x, y, w, h, self.radius)
            cr.set_source_rgba(*self.color("fg", 0.35))
            cr.set_line_width(1)
            cr.set_dash([4, 3])
            cr.stroke()
            cr.set_dash([])
            layout.set_ellipsize(Pango.EllipsizeMode.END)
            layout.set_width(int((w - 36) * Pango.SCALE))
            layout.set_font_description(Pango.FontDescription.from_string("Sans Bold 8.5"))
            layout.set_text(item[2], -1)
            cr.set_source_rgba(*self.color("fg", 0.7))
            cr.move_to(x + 10, y + 4)
            PangoCairo.show_layout(cr, layout)
            layout.set_font_description(Pango.FontDescription.from_string("Sans 7.5"))
            layout.set_text(self.missing_text, -1)
            cr.set_source_rgba(*self.color("dim"))
            cr.move_to(x + 10, y + 18)
            PangoCairo.show_layout(cr, layout)
            cr.set_source_rgba(*self.color("fg", 0.7))
            for dot in range(3):
                cr.new_path()
                cr.arc(x + w - 12, y + h / 2 - 4 + dot * 4, 1.3, 0, 2 * math.pi)
                cr.fill()
        layout.set_width(-1)

    def draw_add_card(self, cr, layout, key):
        """A card's + card(s) at its end (Maprisma's MapAddCard): dashed, + in the accent colour, what
        each adds and where from; before them the programs not installed yet."""
        self.draw_missing(cr, layout, key)
        if key not in self.add_rects:
            return
        for (x, y, w, h), (kind, target) in self.add_rects[key]:
            self.rounded(cr, x, y, w, h, self.radius)
            cr.set_source_rgba(*self.color("fg", 0.4))
            cr.set_line_width(1)
            cr.set_dash([4, 3])
            cr.stroke()
            cr.set_dash([])
            label, hint = self.add_texts.get(kind, ("", ""))
            if kind == "model":
                name = next((n.label for n in self.graph.nodes if n.id == f"runtime:{target}"), target)
                hint = hint.format(name)
            layout.set_width(-1)
            layout.set_font_description(Pango.FontDescription.from_string("Sans Bold 12"))
            layout.set_text("+", -1)
            cr.set_source_rgba(*self.color("accent"))
            cr.move_to(x + 10, y + (h - layout.get_pixel_size()[1]) / 2)
            PangoCairo.show_layout(cr, layout)
            layout.set_ellipsize(Pango.EllipsizeMode.END)
            layout.set_width(int((w - 40) * Pango.SCALE))
            layout.set_font_description(Pango.FontDescription.from_string("Sans Bold 8.5"))
            layout.set_text(label, -1)
            cr.set_source_rgba(*self.color("fg", 0.9))
            cr.move_to(x + 28, y + 4)
            PangoCairo.show_layout(cr, layout)
            layout.set_font_description(Pango.FontDescription.from_string("Sans 7.5"))
            layout.set_text(hint, -1)
            cr.set_source_rgba(*self.color("dim"))
            cr.move_to(x + 28, y + 18)
            PangoCairo.show_layout(cr, layout)
            layout.set_width(-1)

    def status_at(self, x, y):
        """The column whose state symbol is at (x, y), or None."""
        for column, (sx, sy, sw, sh) in self.status_rects.items():
            if sx <= x <= sx + sw and sy <= y <= sy + sh:
                return column
        return None

    def summary_at(self, x, y):
        """The column whose summary card is at (x, y), or None."""
        for column, (sx, sy, sw, sh) in self.summaries.items():
            if sx <= x <= sx + sw and sy <= y <= sy + sh:
                return column
        return None

    def draw_summaries(self, cr, layout):
        """Maprisma's column cards: the column's name, how many boxes are on it and how many more are
        available (or found on this PC), and Expand (⤢) to the column's own page. A column with nothing
        on it yet: a dashed card that says so."""
        for column, (x, y, w, h) in self.summaries.items():
            on = sum(1 for n in self.shown(column) if n.kind != "more" and not n.dim and n.status != "missing")
            available, found = self.summary_counts(column) if self.summary_counts is not None else (0, 0)
            empty = on == 0
            pal = self.palette_3d() if getattr(self, "three_d_group_cards", True) else None
            if pal is not None:
                # Maprisma's column card as a block (Map3dBlock), as deep as its column's boxes; an empty
                # column's lies nearly flat.
                face = map_3d.mix(pal.bg, pal.fg, 0.0 if empty else 0.07)
                depth = self.block_depths[("summary", column)] = map_3d.block_depth(column, dimmed=empty)
                map_3d.paint_block_back(cr, x, y, w, h, self.radius + 2, face, depth, pal, dimmed=empty)
                map_3d.rounded(cr, x, y, w, h, self.radius + 2)     # its face, edge to edge with its walls
                cr.set_source_rgba(*face, 1.0)
                cr.fill()
                if not empty:                                       # the sheen over the face (foreground)
                    map_3d.paint_block_front(cr, x, y, w, h, self.radius + 2, pal)
            self.rounded(cr, x, y, w, h, self.radius + 2)
            if empty:
                cr.set_source_rgba(*self.color("fg", 0.45))
                cr.set_line_width(1)
                cr.set_dash([4, 3])
                cr.stroke()
                cr.set_dash([])
            elif pal is not None:
                cr.new_path()
            else:
                cr.set_source_rgba(*self.color("fg", 0.07))
                cr.fill()
            texts = self.summary_texts
            detail = (texts[1].format(found) if found else texts[2]) if empty else texts[0].format(on, available)
            controls = getattr(self, "header_controls", None) and w * self.zoom >= 110 and h * self.zoom >= 28
            room = w - 24 - (58 / self.zoom if controls else 14)
            tx = x + 12
            level = self.column_status.get(column)
            if level is not None and not empty:
                cx, cy, r = tx + 7, y + h / 2, 7
                self.status_rects[column] = (tx - 2, y + 4, 2 * r + 4, h - 8)
                tone = {"warn": "red", "hint": "yellow"}.get(level, "green")
                cr.new_path()
                cr.set_source_rgba(*self.color(tone))
                cr.set_line_width(1.6)
                if level == "ok":
                    cr.arc(cx, cy, r, 0, 2 * math.pi)
                    cr.stroke()
                    cr.move_to(cx - 3.2, cy + 0.2)
                    cr.line_to(cx - 0.8, cy + 2.6)
                    cr.line_to(cx + 3.4, cy - 2.4)
                    cr.stroke()
                else:
                    if level == "warn":
                        cr.arc(cx, cy, r, 0, 2 * math.pi)
                    else:
                        cr.move_to(cx, cy - r)
                        cr.line_to(cx + r, cy + r * 0.8)
                        cr.line_to(cx - r, cy + r * 0.8)
                        cr.close_path()
                    cr.fill()
                    cr.set_source_rgba(*self.color("bg"))
                    cr.rectangle(cx - 0.9, cy - 3.6, 1.8, 4.2)
                    cr.fill()
                    cr.new_path()
                    cr.arc(cx, cy + 2.6, 1.0, 0, 2 * math.pi)
                    cr.fill()
                tx += 2 * r + 8
                room -= 2 * r + 8
            if empty:
                layout.set_width(-1)
                layout.set_font_description(Pango.FontDescription.from_string("Sans Bold 11"))
                layout.set_text("+", -1)
                cr.set_source_rgba(*self.color("fg", 0.8))
                cr.move_to(tx, y + (h - layout.get_pixel_size()[1]) / 2)
                PangoCairo.show_layout(cr, layout)
                tx += 16
                room -= 16
            layout.set_ellipsize(Pango.EllipsizeMode.END)
            layout.set_width(int(room * Pango.SCALE))
            layout.set_font_description(Pango.FontDescription.from_string("Sans Bold 9"))
            layout.set_text(self.column_titles.get(column, ""), -1)
            cr.set_source_rgba(*self.color("fg", 0.95))
            cr.move_to(tx, y + 9)
            PangoCairo.show_layout(cr, layout)
            layout.set_font_description(Pango.FontDescription.from_string("Sans 7.5"))
            layout.set_text(detail, -1)
            cr.set_source_rgba(*self.color("fg", 0.75))
            cr.move_to(tx, y + 27)
            PangoCairo.show_layout(cr, layout)
            if controls:
                continue
            # Expand: Maprisma's open_in_full, two arrows out of the corners.
            ex, ey, r = x + w - 18, y + h / 2, 4.5
            cr.set_source_rgba(*self.color("fg", 0.85))
            cr.set_line_width(1.3)
            for sx, sy in ((1, -1), (-1, 1)):
                tipx, tipy = ex + sx * r, ey + sy * r
                cr.move_to(ex + sx * 1, ey + sy * 1)
                cr.line_to(tipx, tipy)
                cr.move_to(tipx - sx * 3, tipy)
                cr.line_to(tipx, tipy)
                cr.line_to(tipx, tipy - sy * 3)
            cr.stroke()
        layout.set_width(-1)

    def draw_chevron(self, cr, cx, cy, folded):
        """A small filled triangle at (cx, cy): pointing down while the card is open, right when folded."""
        cr.set_source_rgba(*self.color("dim", 0.9))
        if folded:
            cr.move_to(cx - 2, cy - 4)
            cr.line_to(cx + 3, cy)
            cr.line_to(cx - 2, cy + 4)
        else:
            cr.move_to(cx - 4, cy - 2)
            cr.line_to(cx + 4, cy - 2)
            cr.line_to(cx, cy + 3)
        cr.close_path()
        cr.fill()

    def card_header_at(self, x, y):
        """The group key whose card header is at (x, y), the top-most card first."""
        for key, (cx, cy, cw, _ch), *_rest in reversed(self.group_labels):
            if cx <= x <= cx + cw and cy <= y <= cy + CARD_HEAD:
                return key
        return None

    def card_at(self, x, y):
        for key, (cx, cy, cw, ch), *_rest in reversed(self.group_labels):
            if cx <= x <= cx + cw and cy <= y <= cy + ch:
                return key
        return None

    def tile_glyph(self, node) -> tuple[str, str]:
        """(glyph, font) of a box's icon tile: an agent's own icon, else one for its kind."""
        if node.icon:
            return node.icon, node.icon_font
        if node.kind == "mcp":
            return glyph(MCP_GLYPHS.get(node.label, "app")), ""
        return glyph(TILE_GLYPHS.get(node.kind, "package")), ""

    _SVGS: dict = {}           # (icon name, colour) -> Rsvg.Handle with that colour's stylesheet

    def draw_icon(self, cr, text: str, font: str, x: float, y: float, size: float, rgba) -> bool:
        """A glyph from the app's own icons (icons.py) in one colour, in the square (x, y, size);
        False when there is no stored icon for it (then the caller draws the font's glyph)."""
        name = icons.name_for(text, font)
        path = icons.path_for(name) if name else None
        if path is None:
            return False
        try:
            gi.require_version("Rsvg", "2.0")
            from gi.repository import Rsvg
        except (ImportError, ValueError):
            return False
        key = (name, tuple(round(c, 3) for c in rgba))
        handle = self._SVGS.get(key)
        if handle is None:
            try:
                handle = Rsvg.Handle.new_from_file(str(path))
                r, g, b, a = (max(0.0, min(1.0, c)) for c in rgba)
                handle.set_stylesheet(f"* {{ fill: rgba({r * 255:.0f},{g * 255:.0f},{b * 255:.0f},{a:.3f}) "
                                      f"!important; stroke: none !important; }}".encode())
            except Exception:
                return False
            if len(self._SVGS) > 400:
                self._SVGS.clear()
            self._SVGS[key] = handle
        viewport = Rsvg.Rectangle()
        viewport.x, viewport.y, viewport.width, viewport.height = x, y, size, size
        try:
            handle.render_document(cr, viewport)
        except Exception:
            return False
        return True

    def draw_tile(self, cr, layout, node, x, y, h, faded, alpha, use) -> float:
        """The icon tile at a box's start, tinted in the colour of the kind's lines, with the status
        dot on its corner (green running, yellow stopped, grey not installed; a ring while
        generating). Returns where the text starts."""
        size = h - 14
        tx, ty = x + 7, y + (h - size) / 2
        tone = TILE_TONES.get(node.kind, "accent")
        self.rounded(cr, tx, ty, size, size, min(self.radius, 7))
        cr.set_source_rgba(*self.color(tone, 0.18 * (0.4 if faded else 1.0)))
        cr.fill()
        text, font = self.tile_glyph(node)
        colour = self.color(tone if tone != "muted" else "fg", alpha)
        inner = size * 0.62
        if not self.draw_icon(cr, text, font, tx + (size - inner) / 2, ty + (size - inner) / 2, inner, colour):
            family = "omarchy" if font == "omarchy" else "JetBrainsMono Nerd Font, Symbols Nerd Font"
            layout.set_font_description(Pango.FontDescription.from_string(f"{family} 13"))
            layout.set_width(-1)
            layout.set_text(text, -1)
            glyph_w, glyph_h = layout.get_pixel_size()
            cr.set_source_rgba(*colour)
            cr.move_to(tx + (size - glyph_w) / 2, ty + (size - glyph_h) / 2)
            PangoCairo.show_layout(cr, layout)
        if node.status:
            name = {"running": "green", "stopped": "yellow", "noserver": "yellow"}.get(node.status, "muted")
            cx, cy = tx + size - 1, ty + size - 1
            cr.set_source_rgba(*self.color("bg", 1.0))
            cr.arc(cx, cy, 5.5, 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgba(*self.color(name, 0.35 if faded else 1.0))
            cr.arc(cx, cy, 4, 0, 2 * math.pi)
            cr.fill()
            if node.kind == "runtime" and use is not None and use.vram >= 256 * 1024 ** 2 and self.usage.generating:
                # Working: a ring around the dot, as LLM Monitor's "generating".
                cr.set_source_rgba(*self.color("accent", 0.35 if faded else 1.0))
                cr.set_line_width(1.5)
                cr.arc(cx, cy, 7.5, 0, 2 * math.pi)
                cr.stroke()
        return tx + size + 9

    def draw_check(self, cr, layout, x, y):
        """A selected box's badge: ✓ on the accent colour (round, or square with Square corners)."""
        self.rounded(cr, x, y, 16, 16, 8 if self.radius else 0)
        cr.set_source_rgba(*self.color("accent"))
        cr.fill()
        layout.set_font_description(Pango.FontDescription.from_string("Sans Bold 8"))
        layout.set_width(-1)
        layout.set_text("✓", -1)
        text_w, text_h = layout.get_pixel_size()
        cr.set_source_rgba(*self.color("bg"))
        cr.move_to(x + (16 - text_w) / 2, y + (16 - text_h) / 2)
        PangoCairo.show_layout(cr, layout)

    def draw_start(self, cr, layout, node_id, x, y, w, h, faded, right=None) -> int:
        """An agent's start button (▶), left of the tick; while it runs here a stop button in its
        place. While instances run outside this window (terminal windows, background), a stop button
        left of it: a menu of them, to end one. Its console is drawn by draw_console, left of the
        battery. Returns the room they take."""
        state = self.start_state(node_id) if self.start_state is not None else ""
        sx = (right if right is not None else x + w - PIN_W - (24 if node_id in self.selected else 4)) - START_W
        sy = y + (h - START_W) / 2
        hot = node_id == self.hover
        if state == "show":
            self.stop_rects[node_id] = (sx, sy, START_W, START_W)
            icon_background(self, cr, "stop_rects", node_id)
            self.draw_square_button(cr, layout, sx, sy, STOP, "red", True, hot, faded)
        else:
            self.start_rects[node_id] = (sx, sy, START_W, START_W)
            icon_background(self, cr, "start_rects", node_id)
            self.draw_square_button(cr, layout, sx, sy, PLAY, "fg", False, hot, faded)
        if self.outside_count is None or not self.outside_count(node_id):
            return START_W + 4
        left = sx - START_W - 4
        self.halt_rects[node_id] = (left, sy, START_W, START_W)
        icon_background(self, cr, "halt_rects", node_id)
        self.draw_square_button(cr, layout, left, sy, STOP, "red", True, hot, faded)
        return 2 * (START_W + 4)

    def draw_console(self, cr, layout, node_id, right, y, h, faded) -> int:
        """A running agent's console ending at `right`: it runs here ("show": its terminal pane) or
        in a terminal window of its own ("outside": brings that window to the front). Returns the
        room it takes (none while it does not run)."""
        state = self.start_state(node_id) if self.start_state is not None else ""
        if state not in ("show", "outside"):
            return 0
        left, sy = right - START_W, y + (h - START_W) / 2
        self.console_rects[node_id] = (left, sy, START_W, START_W)
        icon_background(self, cr, "console_rects", node_id)
        self.draw_square_button(cr, layout, left, sy, CONSOLE, "accent", True, node_id == self.hover, faded)
        return START_W + 4

    def draw_runtime_stop(self, cr, layout, node_id, x, y, w, h, faded) -> int:
        """A local LLM holding GPU memory: a stop button (it asks: stop, or only free the memory)."""
        sx = x + w - PIN_W - (24 if node_id in self.selected else 4) - START_W
        sy = y + (h - START_W) / 2
        self.stop_rects[node_id] = (sx, sy, START_W, START_W)
        icon_background(self, cr, "stop_rects", node_id)
        self.draw_square_button(cr, layout, sx, sy, STOP, "red", True, node_id == self.hover, faded)
        return START_W + 4

    def draw_square_button(self, cr, layout, sx, sy, glyph_, tone, lit, hot, faded):
        """A small square button with a glyph: tinted in `tone` when lit (a running agent's)."""
        self.rounded(cr, sx, sy, START_W, START_W, min(self.radius, 4))
        cr.set_source_rgba(*self.color(tone if lit else "fg", (0.18 if lit else 0.08) * (0.4 if faded else 1)))
        cr.fill_preserve()
        cr.set_source_rgba(*self.color(tone if hot or lit else "fg", (0.9 if hot else 0.3)
                                       * (0.4 if faded else 1)))
        cr.set_line_width(1)
        cr.stroke()
        colour = self.color(tone if hot or lit else "fg", 0.4 if faded else 1.0)
        if not self.draw_icon(cr, glyph_, "", sx + 3, sy + 3, START_W - 6, colour):
            layout.set_font_description(Pango.FontDescription.from_string("JetBrainsMono Nerd Font, Symbols Nerd Font 9"))
            layout.set_width(-1)
            layout.set_ellipsize(Pango.EllipsizeMode.NONE)
            layout.set_text(glyph_, -1)
            text_w, text_h = layout.get_pixel_size()
            cr.set_source_rgba(*colour)
            cr.move_to(sx + (START_W - text_w) / 2, sy + (START_W - text_h) / 2)
            PangoCairo.show_layout(cr, layout)

    def draw_battery(self, cr, node_id, right, y, h, faded) -> int:
        """A small battery ending at `right`: filled to what is left of the tightest limit, green,
        yellow or red at the levels of Settings › Costs. Returns the room it takes. A local LLM's
        free GPU memory is a memory chip in the same colours instead (as Maprisma's)."""
        if node_id.startswith("runtime:"):
            return self.draw_memory_chip(cr, node_id, right, y, h, faded)
        left, colour, _tip = self.batteries[node_id]
        bw, bh = 20, 10
        bx, by = right - bw - 5, y + (h - bh) / 2
        self.battery_rects[node_id] = (bx - 2, by - 4, bw + 6, bh + 8)
        alpha = 0.4 if faded else 1.0
        cr.set_source_rgba(*self.color("fg", 0.55 * alpha))
        cr.set_line_width(1)
        cr.rectangle(bx + 0.5, by + 0.5, bw - 1, bh - 1)
        cr.stroke()
        cr.rectangle(bx + bw, by + 3, 2, bh - 6)          # the nub
        cr.fill()
        cr.set_source_rgba(*self.color(colour, alpha))
        cr.rectangle(bx + 2, by + 2, max(1.5, (bw - 4) * left), bh - 4)
        cr.fill()
        return bw + 9

    def draw_memory_chip(self, cr, node_id, right, y, h, faded) -> int:
        """A running local LLM's free GPU memory: a small memory chip ending at `right`, green,
        yellow or red as a battery would be (its tooltip says how much is free). Returns its room."""
        _left, colour, _tip = self.batteries[node_id]
        cx, cy = right - CHIP_SIZE / 2 - CHIP_PIN - 5, y + h / 2
        room = CHIP_SIZE + 2 * CHIP_PIN + 4
        self.battery_rects[node_id] = (cx - room / 2, cy - room / 2, room, room)
        paint_memory_chip(cr, cx, cy, self.color(colour, 0.4 if faded else 1.0))
        return room + 3

    def draw_cost(self, cr, layout, node_id, right, y, h, faded) -> int:
        """Today's cost ending at `right` ("$3.40 today"), small, in its colour against a day's limit (as
        a battery's): an agent paid per token has no limits for a battery. Returns the room it takes."""
        layout.set_font_description(Pango.FontDescription.from_string("Sans 7.5"))
        layout.set_width(-1)
        layout.set_ellipsize(Pango.EllipsizeMode.NONE)
        layout.set_text(self.costs[node_id][0], -1)
        tw, th = layout.get_pixel_size()
        tx, ty = right - tw - 5, y + (h - th) / 2
        self.cost_rects[node_id] = (tx - 2, ty - 2, tw + 4, th + 4)
        cr.set_source_rgba(*self.color(self.costs[node_id][2], 0.4 if faded else 1.0))
        cr.move_to(tx, ty)
        PangoCairo.show_layout(cr, layout)
        return tw + 9

    def draw_traffic(self, cr, node_id, right, y, h, faded) -> int:
        """⇅ ending at `right`: an arrow down (in) and one up (out), in the accent colour while the
        agent moves data, dim when it is quiet. Returns the room it takes."""
        _rate_in, _rate_out, moving = self.traffic[node_id]
        aw, ah = 14, 12
        ax, ay = right - aw - 5, y + (h - ah) / 2
        self.traffic_rects[node_id] = (ax - 3, ay - 4, aw + 6, ah + 8)
        icon_background(self, cr, "traffic_rects", node_id)
        cr.set_source_rgba(*self.color("accent" if moving else "dim", 0.4 if faded else 1.0))
        self.traffic_arrows(cr, ax, ay, aw, ah)
        return aw + 9

    def draw_subagents(self, cr, node_id, right, y, h, faded) -> int:
        """The subagents mark ending at `right`: the agent's dot branching to its helpers', in the accent
        colour while one works, dim while it only has finished ones listed. Returns the room it takes."""
        aw, ah = 14, 12
        ax, ay = right - aw - 5, y + (h - ah) / 2
        self.subagent_rects[node_id] = (ax - 3, ay - 4, aw + 6, ah + 8)
        icon_background(self, cr, "subagent_rects", node_id)
        working = self.subagents[node_id][0]
        cr.set_source_rgba(*self.color("accent" if working else "dim", 0.4 if faded else 1.0))
        self.subagents_mark(cr, ax, ay, aw, ah)
        return aw + 9

    @staticmethod
    def subagents_mark(cr, ax, ay, aw, ah):
        """A small tree in the source colour set: one dot at the left, lines to two at the right."""
        cr.set_line_width(1.4)
        root, top, bottom = (ax + 2.5, ay + ah / 2), (ax + aw - 2.5, ay + 2.5), (ax + aw - 2.5, ay + ah - 2.5)
        for end in (top, bottom):
            cr.move_to(*root)
            cr.curve_to(root[0] + 5, root[1], end[0] - 6, end[1], *end)
            cr.stroke()
        for cx, cy, r in ((*root, 2.4), (*top, 2.0), (*bottom, 2.0)):
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.fill()

    @staticmethod
    def traffic_arrows(cr, ax, ay, aw, ah):
        """⇅ in the source colour set: an arrow down (in) at the left, one up (out) at the right
        (the map's boxes, the legend, the header's network button)."""
        cr.set_line_width(1.6)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        for cx, down in ((ax + 4, True), (ax + aw - 4, False)):
            top, bottom = ay + 1, ay + ah - 1
            cr.move_to(cx, top)
            cr.line_to(cx, bottom)
            tip = bottom if down else top
            back = -3.5 if down else 3.5
            cr.move_to(cx - 3, tip + back)
            cr.line_to(cx, tip)
            cr.line_to(cx + 3, tip + back)
            cr.stroke()
        cr.set_line_cap(cairo.LINE_CAP_BUTT)

    def draw_pin(self, cr, layout, node_id, x, y, w, faded):
        """The pin at the top right: filled when pinned, an outline while the box is hovered."""
        pinned = node_id in self.pinned
        self.pin_rects[node_id] = (x + w - PIN_W - 2, y + 1, PIN_W, PIN_W)
        icon_background(self, cr, "pin_rects", node_id)
        if not pinned and node_id != self.hover:
            return
        colour = self.color("accent" if pinned else "dim", 0.4 if faded and not pinned else 1.0)
        if self.draw_icon(cr, PIN if pinned else PIN_OUTLINE, "", x + w - PIN_W - 1, y + 2, PIN_W - 2, colour):
            return
        layout.set_font_description(Pango.FontDescription.from_string("JetBrainsMono Nerd Font, Symbols Nerd Font 9"))
        layout.set_width(-1)
        layout.set_text(PIN if pinned else PIN_OUTLINE, -1)
        cr.set_source_rgba(*colour)
        text_w, _text_h = layout.get_pixel_size()
        cr.move_to(x + w - PIN_W - 2 + (PIN_W - text_w) / 2, y + 2)
        PangoCairo.show_layout(cr, layout)

    @staticmethod
    def rounded_top(cr, x, y, w, h, r):
        """A bar: rounded at its data end (the top), square on the baseline."""
        r = min(r, h, w / 2)
        cr.new_sub_path()
        cr.move_to(x, y + h)
        cr.line_to(x, y + r)
        if r > 0:
            cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
            cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        else:
            cr.line_to(x + w, y)
        cr.line_to(x + w, y + h)
        cr.close_path()

    @staticmethod
    def rounded(cr, x, y, w, h, r):
        r = min(r, h / 2, w / 2)
        if r <= 0:
            cr.rectangle(x + 0.5, y + 0.5, w - 1, h - 1)
            return
        x, y, w, h = x + 0.5, y + 0.5, w - 1, h - 1
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()


class Meter(Gtk.DrawingArea):
    """A thin rounded bar split into parts, as LLM Monitor's GPU memory and
    activity meters: parts = [(fraction, colour name, alpha)], the rest is the
    empty track. `colors`: a function (name, alpha) -> rgba, the map's palette."""

    def __init__(self, colors, width: int = 120, height: int = 8):
        super().__init__()
        self.colors = colors
        self.parts = []
        self.set_content_width(width)
        self.set_content_height(height)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(self.on_draw)

    def set_parts(self, parts):
        self.parts = list(parts)
        self.queue_draw()

    def on_draw(self, _area, cr, width, height):
        radius = height / 2
        MapView.rounded(cr, 0, 0, width, height, radius)
        cr.set_source_rgba(*self.colors("fg", 0.12))
        cr.fill_preserve()
        cr.save()
        cr.clip()
        x = 0.0
        for fraction, name, alpha in self.parts:
            part = width * max(0.0, min(1.0, fraction))
            cr.rectangle(x, 0, part, height)
            cr.set_source_rgba(*self.colors(name, alpha))
            cr.fill()
            x += part
        cr.restore()


class FlowLayer(Gtk.Widget):
    """The lights on running agents' paths, drawn over the map in a layer of their own: only this
    layer is drawn again each frame (the map's drawing stays as it is), and it takes no clicks.

    Against flicker: drawn on a steady beat of FLOW_FPS frames a second; positions follow
    one steady clock, so a new drawing of the map never moves or restarts them; an agent's lights
    fade in and out (FLOW_FADE) instead of switching, and keep running FLOW_GRACE seconds after
    the agent was last seen running, so a missed process check does not blink them.

    Each comet is drawn into a small Cairo image of its own, each usage box into a texture kept
    while it shows the same: one image as large as the map had to be painted and uploaded to the
    GPU every frame (about 3x the time with one agent flowing). GSK strokes instead were slower
    still with several agents: hundreds of nodes made in Python per frame. 30 drawings a second
    look smooth enough and cost less than a third of 60 (measured on 4K at scale 2: main thread
    17 % -> 5 %), whatever the display's own refresh rate."""

    FLOW_FPS = 30

    def __init__(self, view: MapView):
        super().__init__()
        self.view = view
        self.tick = None             # the frame-clock callback while lights flow or fade
        self.last = 0                # frame time (µs) of the last tick
        self.paths = {}              # agent id -> its edges, last known (kept while fading out)
        self.visible = set()         # agents whose path the map draws bold now
        self.running = set()         # agents running at the map's last drawing
        self.stopped = {}            # agent id -> monotonic time it was no longer seen running
        self.levels = {}             # agent id -> 0..1, how bright its lights are now
        self.drawn_at = 0            # frame time (µs) the last drawing was due
        self.box_textures = {}       # agent id -> (what its usage box shows, (texture, bounds) or None)
        self.set_can_target(False)
        # Hidden (the window closed to the background): no ticks at all, back when shown again.
        self.connect("unmap", lambda *_: self.pause())
        self.connect("map", lambda *_: self.follow())

    def update(self, paths, running):
        """From each drawing of the map: the agents' bold paths and which agents run."""
        now = GLib.get_monotonic_time() / 1e6
        for agent in self.running - running:
            self.stopped[agent] = now
        for agent in running:
            self.stopped.pop(agent, None)
        self.running = set(running)
        self.visible = {agent for agent, _edges in paths}
        self.paths.update(paths)
        self.follow()

    def target(self, agent: str, now: float) -> float:
        if agent not in self.visible:
            return 0.0
        if agent in self.running:
            return 1.0
        stopped = self.stopped.get(agent)
        return 1.0 if stopped is not None and now - stopped < MapView.FLOW_GRACE else 0.0

    def follow(self):
        """Tick on every frame while anything is lit or should be; stop when all is dark."""
        now = GLib.get_monotonic_time() / 1e6
        busy = self.get_mapped() and (any(self.target(a, now) > 0 for a in self.paths)
                                      or any(v > 0 for v in self.levels.values()))
        if busy and self.tick is None:
            self.last = self.drawn_at = 0
            self.tick = self.add_tick_callback(self.on_tick)
        elif not busy and self.tick is not None:
            self.remove_tick_callback(self.tick)
            self.tick = None
            self.queue_draw()        # no lights left over

    def pause(self):
        if self.tick is not None:
            self.remove_tick_callback(self.tick)
            self.tick = None

    def on_tick(self, _widget, clock):
        if not self.get_mapped():
            self.tick = None
            return GLib.SOURCE_REMOVE
        frame = clock.get_frame_time()
        step = min(0.1, (frame - self.last) / 1e6) if self.last else 0.0
        self.last = frame
        now = GLib.get_monotonic_time() / 1e6
        for agent in list(self.paths):
            goal, level = self.target(agent, now), self.levels.get(agent, 0.0)
            change = step / MapView.FLOW_FADE
            level = min(goal, level + change) if goal > level else max(goal, level - change)
            if level <= 0 and goal <= 0:
                self.levels.pop(agent, None)
                self.paths.pop(agent, None)
                self.stopped.pop(agent, None)
            else:
                self.levels[agent] = level
        period = 1e6 / self.FLOW_FPS
        if frame >= self.drawn_at + period - 2000 or not self.paths:   # on a steady beat; 2 ms early is fine
            self.drawn_at = max(self.drawn_at + period, frame - period)
            self.queue_draw()
        if not self.paths:
            self.tick = None
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def do_snapshot(self, snapshot):
        view = self.view
        if not self.levels or view.graph is None or not view.animations_allowed():
            return
        try:
            marks = view.flow_marks(list(self.paths.items()), GLib.get_monotonic_time() / 1e6, self.levels)
            boxes = [self.usage_texture(agent, edges) for agent, edges in self.paths.items()
                     if agent.startswith("agent:")]
        except KeyError:
            return                   # a box went away since the map was drawn: the next drawing fixes it
        if view.working is not None and view.animations_allowed() and view.link is None:
            now = GLib.get_monotonic_time() / 1e6
            for agent in self.running.intersection(view.boxes):
                if not agent.startswith("agent:"):
                    continue
                x, y, w, h = view.boxes[agent]
                phase = (now % 1.6) / 1.6
                center = x + w / 2, y + 1
                accent = view.color("accent")[:3]
                marks.append(("dot", *center, 4 + 8 * phase, (*accent, .55 * (1 - phase))))
                marks.append(("dot", *center, 3, (*accent, 1.0)))
        for comet in comets(marks):
            cr = small_cairo(snapshot, comet_bounds(comet), view.zoom)
            draw_marks(cr, comet)
        for texture, bounds in filter(None, boxes):
            snapshot.append_texture(texture, bounds)

    def usage_texture(self, agent: str, edges):
        """(texture, bounds) of the agent's usage statistics box, or None. Its text changes about once a
        second, so it is drawn once into a texture (which the GPU keeps) and only drawn again when what
        it shows, where, how large or in which colour changes."""
        view = self.view
        level = round(self.levels.get(agent, 0.0), 2)
        if view.ub.get(agent) is None or not edges or edges[0].source != agent or level <= 0:
            self.box_textures.pop(agent, None)
            return None
        scale = self.get_scale_factor()
        key = (view.ub[agent], view.usage_items, view.usage_size, view.edge_points(edges[0]), level, view.zoom,
               view.line_color(edges[0]), id(view.colors), scale)
        cached = self.box_textures.get(agent)
        if cached is not None and cached[0] == key:
            return cached[1]
        glyphs = view.usage_glyphs(agent, edges, level, self.create_pango_layout(None))
        made = usage_texture(glyphs, view.usage_font(), view.UB_GAP, view.zoom, scale) if glyphs else None
        self.box_textures[agent] = (key, made)
        return made


def usage_texture(glyphs, font, gap: float, zoom: float, scale: int):
    """MapView.usage_glyphs drawn into a texture: (Gdk.Texture, Graphene.Rect where it goes)."""
    reach = max(max(g[4], g[5]) for g in glyphs) + gap + 2
    x0, y0 = min(g[1] for g in glyphs) - reach, min(g[2] for g in glyphs) - reach
    x1, y1 = max(g[1] for g in glyphs) + reach, max(g[2] for g in glyphs) + reach
    width, height = math.ceil((x1 - x0) * zoom * scale), math.ceil((y1 - y0) * zoom * scale)
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    cr = cairo.Context(surface)
    cr.scale(zoom * scale, zoom * scale)
    cr.translate(-x0, -y0)
    draw_glyphs(cr, glyphs, font, gap)
    return cairo_texture(surface), Graphene.Rect().init(x0 * zoom, y0 * zoom, width / scale, height / scale)


def cairo_texture(surface) -> Gdk.Texture:
    """A Cairo image surface (ARGB32, premultiplied) as a texture."""
    surface.flush()
    return Gdk.MemoryTexture.new(surface.get_width(), surface.get_height(), Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED,
                                 GLib.Bytes.new(bytes(surface.get_data())), surface.get_stride())


def comets(marks):
    """MapView.flow_marks split into comets: each ends with its head's dot."""
    comet = []
    for mark in marks:
        comet.append(mark)
        if mark[0] == "dot":
            yield comet
            comet = []
    if comet:
        yield comet


def comet_bounds(marks) -> tuple:
    """(x0, y0, x1, y1) around a comet's marks, line widths and glow included."""
    xs, ys = [], []
    for mark in marks:
        if mark[0] == "line":
            reach = mark[5] / 2 + 1
            xs += [mark[1] - reach, mark[1] + reach, mark[3] - reach, mark[3] + reach]
            ys += [mark[2] - reach, mark[2] + reach, mark[4] - reach, mark[4] + reach]
        else:
            reach = mark[3] + 1
            xs += [mark[1] - reach, mark[1] + reach]
            ys += [mark[2] - reach, mark[2] + reach]
    return min(xs), min(ys), max(xs), max(ys)


def small_cairo(snapshot, bounds, zoom: float):
    """A Cairo context for just this part of the layer (map coordinates, drawn at `zoom`): a small
    image to paint and upload each frame instead of one as large as the map."""
    x0, y0, x1, y1 = (math.floor(bounds[0] * zoom), math.floor(bounds[1] * zoom),
                      math.ceil(bounds[2] * zoom), math.ceil(bounds[3] * zoom))
    cr = snapshot.append_cairo(Graphene.Rect().init(x0, y0, x1 - x0, y1 - y0))
    cr.scale(zoom, zoom)
    return cr


def draw_marks(cr, marks):
    """MapView.flow_marks with Cairo."""
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    for mark in marks:
        if mark[0] == "line":
            _kind, ax, ay, bx, by, width, rgba_ = mark
            cr.set_source_rgba(*rgba_)
            cr.set_line_width(width)
            cr.move_to(ax, ay)
            cr.line_to(bx, by)
            cr.stroke()
        elif mark[0] == "glow":
            _kind, x, y, radius, light, accent, ends = mark
            glow = cairo.RadialGradient(x, y, 0, x, y, radius)
            glow.add_color_stop_rgba(0, *light, 0.8 * ends)
            glow.add_color_stop_rgba(0.35, *accent, 0.35 * ends)
            glow.add_color_stop_rgba(1, *accent, 0.0)
            cr.set_source(glow)
            cr.arc(x, y, radius, 0, 2 * math.pi)
            cr.fill()
        elif mark[0] == "sphere":
            map_3d.paint_sphere(cr, *mark[1:])
        else:
            _kind, x, y, radius, rgba_ = mark
            cr.set_source_rgba(*rgba_)
            cr.arc(x, y, radius, 0, 2 * math.pi)
            cr.fill()


CHIP_SIZE, CHIP_PIN = 12, 2.5


def paint_memory_chip(cr, cx: float, cy: float, rgba) -> None:
    """A memory chip centred on (cx, cy) in `rgba`: a local LLM's free GPU memory (on the map's box
    and on Setup's card), as Maprisma's chip, in a battery's colours."""
    size, pin = CHIP_SIZE, CHIP_PIN
    x0, y0 = cx - size / 2, cy - size / 2
    cr.set_source_rgba(*rgba)
    cr.set_line_width(1.5)
    r = 2
    cr.new_sub_path()
    cr.arc(x0 + size - r - 0.75, y0 + r + 0.75, r, -math.pi / 2, 0)
    cr.arc(x0 + size - r - 0.75, y0 + size - r - 0.75, r, 0, math.pi / 2)
    cr.arc(x0 + r + 0.75, y0 + size - r - 0.75, r, math.pi / 2, math.pi)
    cr.arc(x0 + r + 0.75, y0 + r + 0.75, r, math.pi, 3 * math.pi / 2)
    cr.close_path()
    cr.stroke()
    cr.rectangle(cx - 2.5, cy - 2.5, 5, 5)                 # the die
    cr.fill()
    cr.set_line_width(1.2)
    for i in (0.28, 0.5, 0.72):                            # three pins on each side
        p = i * size
        for ax, ay, bx, by in ((x0 + p, y0, x0 + p, y0 - pin), (x0 + p, y0 + size, x0 + p, y0 + size + pin),
                               (x0, y0 + p, x0 - pin, y0 + p), (x0 + size, y0 + p, x0 + size + pin, y0 + p)):
            cr.move_to(ax, ay)
            cr.line_to(bx, by)
    cr.stroke()


def draw_glyphs(cr, glyphs, font, gap: float):
    """MapView.usage_glyphs with Cairo, each character turned along its line."""
    layout = PangoCairo.create_layout(cr)
    layout.set_font_description(font)
    for char, x, y, angle, width, height, rgba_ in glyphs:
        layout.set_text(char, -1)
        cr.save()
        cr.translate(x, y)
        cr.rotate(angle)
        cr.set_source_rgba(*rgba_)
        cr.move_to(-width / 2, -height - gap)
        PangoCairo.show_layout(cr, layout)
        cr.restore()


class LegendSample(Gtk.DrawingArea):
    """One mark of the map, drawn small for the ⓘ legend as the map draws it:
    "dot:<colour>" / "ring" a box's status dot, "model:<state>" a model's mark
    at the right, "line:<kind>" a line between boxes, "check" a selected box.
    `colors`: a function (name, alpha) -> rgba, the map's palette."""

    def __init__(self, colors, sample: str, width: int = 40, height: int = 18):
        super().__init__()
        self.colors = colors
        self.sample = sample
        self.set_content_width(width)
        self.set_content_height(height)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(self.on_draw)

    def box(self, cr, width, height):
        MapView.rounded(cr, 1, 1, width - 2, height - 2, 4)
        cr.set_source_rgba(*self.colors("fg", 0.05))
        cr.fill_preserve()
        cr.set_source_rgba(*self.colors("fg", 0.3))
        cr.set_line_width(1)
        cr.stroke()

    def on_draw(self, _area, cr, width, height):
        kind, _sep, value = self.sample.partition(":")
        mid = height / 2
        if kind == "traffic":
            # A running agent's ⇅: lit while it moves data, dim when it is quiet.
            cr.set_source_rgba(*self.colors("accent" if value == "moving" else "dim"))
            MapView.traffic_arrows(cr, (width - 14) / 2, (height - 12) / 2, 14, 12)
            return
        if kind == "dot":
            # As the boxes now (Maprisma's): running filled in the accent colour, installed plain,
            # not installed a dashed row.
            MapView.rounded(cr, 1, 1, width - 2, height - 2, 4)
            if value == "muted":
                cr.set_source_rgba(*self.colors("fg", 0.45))
                cr.set_line_width(1)
                cr.set_dash([3, 2])
                cr.stroke()
                cr.set_dash([])
                return
            cr.set_source_rgba(*self.colors("bg"))
            cr.fill_preserve()
            cr.set_source_rgba(*self.colors("accent", 0.25) if value == "green" else self.colors("fg", 0.06))
            cr.fill_preserve()
            cr.set_source_rgba(*self.colors("accent", 0.6) if value == "green" else self.colors("fg", 0.2))
            cr.set_line_width(1.2)
            cr.stroke()
            return
        if kind == "ring":
            # As on a box: the icon tile with the status dot on its corner.
            self.box(cr, width, height)
            size = height - 6
            MapView.rounded(cr, 3, 3, size, size, 3)
            cr.set_source_rgba(*self.colors("accent", 0.18))
            cr.fill()
            cx, cy = 3 + size - 1, 3 + size - 1
            cr.set_source_rgba(*self.colors("bg"))
            cr.arc(cx, cy, 5, 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgba(*self.colors("green" if kind == "ring" else value))
            cr.arc(cx, cy, 3.5, 0, 2 * math.pi)
            cr.fill()
            if kind == "ring":
                cr.set_source_rgba(*self.colors("accent"))
                cr.set_line_width(1.5)
                cr.arc(cx, cy, 6.5, 0, 2 * math.pi)
                cr.stroke()
        elif kind == "model":
            self.box(cr, width, height)
            if value == "outside":
                MapView.rounded(cr, 1, 1, width - 2, height - 2, 4)
                cr.set_source_rgba(*self.colors("outside", 0.9))
                cr.set_line_width(2)
                cr.stroke()
            cx = width - 10
            if value == "sleeping":
                cr.set_source_rgba(*self.colors("muted"))
                cr.set_line_width(1.5)
                cr.arc(cx, mid, 3.5, 0, 2 * math.pi)
                cr.stroke()
            else:
                cr.set_source_rgba(*self.colors({"loaded": "green", "outside": "outside"}.get(value, "yellow")))
                cr.arc(cx, mid, 4, 0, 2 * math.pi)
                cr.fill()
        elif kind == "check":
            # A selected box: framed 3 px in the accent colour (Maprisma), no badge.
            self.box(cr, width, height)
            MapView.rounded(cr, 1.5, 1.5, width - 3, height - 3, 4)
            cr.set_source_rgba(*self.colors("accent"))
            cr.set_line_width(3)
            cr.stroke()
            return
        elif kind == "line":
            if value in ("error", "warning"):
                color = "red" if value == "error" else "yellow"
                cr.set_source_rgba(*self.colors(color))
                cr.set_line_width(2.4)
                cr.set_line_cap(cairo.LINE_CAP_ROUND)
                cr.set_dash([0.1, 5])
                cr.move_to(2, mid)
                cr.line_to(width - 2, mid)
                cr.stroke()
                cr.set_dash([])
                cx = width / 2
                cr.arc(cx, mid, 7.5, 0, 2 * math.pi)
                cr.set_source_rgba(*self.colors("bg"))
                cr.fill_preserve()
                cr.set_source_rgba(*self.colors(color))
                cr.set_line_width(1.8)
                cr.stroke()
                cr.move_to(cx, mid - 3.8)
                cr.line_to(cx, mid + 0.9)
                cr.stroke()
                cr.arc(cx, mid + 3.4, 1.0, 0, 2 * math.pi)
                cr.fill()
                return
            if value == "collab":
                # Agents working together: the arc in its own colour, a dot at each end.
                cr.set_source_rgba(*self.colors("collab", 0.95))
                cr.set_line_width(1.8)
                cr.move_to(5, mid)
                cr.line_to(width - 5, mid)
                cr.stroke()
                for x in (5, width - 5):
                    cr.arc(x, mid, 2.6, 0, 2 * math.pi)
                    cr.fill()
                return
            if value == "outside":
                # A local LLM used from outside the map: the provider → model line, bold in its colour,
                # with the light's bright head.
                cr.set_source_rgba(*self.colors("outside"))
                cr.set_line_width(2.8)
                cr.move_to(2, mid)
                cr.line_to(width - 2, mid)
                cr.stroke()
                cr.set_source_rgba(*self.colors("fg", 0.9))
                cr.arc(width * 0.62, mid, 2.6, 0, 2 * math.pi)
                cr.fill()
                return
            active = value == "active"
            # As the map's lines (Maprisma): the accent colour, except agents on different models of one LLM
            # (violet) and a model loaded without an agent (light).
            tone = "accent" if active or value not in ("models", "loaded") else EDGE_COLORS[value]
            cr.set_source_rgba(*self.colors(tone, 1.0 if active else 0.8))
            cr.set_line_width(2.8 if active else 2.2 if value == "loaded" else 1.6)
            cr.set_dash([5, 4] if value == "available" else [])
            cr.move_to(2, mid)
            cr.line_to(width - 2, mid)
            cr.stroke()
            cr.set_dash([])
            if active:
                # The flowing light's bright head.
                cr.set_source_rgba(*self.colors("fg", 0.9))
                cr.arc(width * 0.62, mid, 2.6, 0, 2 * math.pi)
                cr.fill()
