#!/usr/bin/env python3
"""AI Agents Map: an app window that shows the AI setup of this computer:
agents, local LLMs and their models, MCP servers and skills, as cards with a
map beside them, details pages and agents running in terminals of their own.

A normal window (app id org.omarchy.aiagentsmap): Hyprland tiles or floats it,
Alt+Tab and workspaces work as for any app. One process: the bar icon and the
launcher entry run ai-agents-map-toggle, which wakes it with SIGUSR1; closing
the window hides it, so agents started in it keep running.
"""

import colorsys
import re
import os
import datetime as dt
import json
import signal
import sys
import threading
import traceback

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

import atexit

import agent_activity
import usage_box
import subagents
import mcp_activity
import agent_details
import ai_helper
import agent_security
import disk_usage
import claude_sessions
import edition
import harnesses
import herdr_state
import addon_api                # the signed add-ons, as in Maprisma
import addon_store
import addons
import desktop
import agent_updates
import agent_profiles
import agents
import ai_core
import connect
from text_guard import TextGuard
import corners
import mcp_catalog
import mcp_ctl
import mcp_updates
import mcp_library
import mcp_registry
import mcp_scan
import mcp_tools
import link_check
import llm_engine
import link_hints
import llm_clients
import jan_ctl
import kobold_ctl
import mcp_update
import skill_update
import skills_ctl
import skills_scan
import skills_web
import runtime_ctl
import install_ctl
import install_recipes
import model_move
import models_ctl
import model_names
import context_ctl
import time
import struct
import shutil
import subprocess
from pathlib import Path
import urllib.parse
import graph
import gpu_usage
import agent_status
import netfetch
import plugin_costs
import terminal_pane
import agent_terminals
import previews
import inventory
import provider_watch
import providers
import i18n
import pidfile
from i18n import _, N_, ngettext
import app_entry
import model_layout
import jobs
import health
import web_sources
import map_3d                   # Settings › Map › 3D map layout
from map_view import ORDER_KEEP, PIN, PIN_OUTLINE, LegendSample, MapView, Meter
from gi.repository import Graphene, PangoCairo  # noqa: E402  (map_view asked for their versions)
from palette import ThemePalette, outside_color
from settings_pages import SettingsPages
from theme_css import ThemeCss
from install_dialog import InstallDialog
from setup_page import SetupPage
from page_parts import PageParts
from models_page import ModelsPage
from connect_page import ConnectPage
from discover_page import DiscoverPage
import live_agents
import map_columns
from configure_menu import ConfigureMenu
from subagents_page import SubagentsPage
from traffic_page import TrafficPage
from smart_check_page import SmartCheckPage
from llm_help_page import LlmHelpPage
from first_agent_page import FirstAgentPage
from projects_page import ProjectsPage  # the AI Project Center's Projects page (WP6)
from reports_page import ReportsPage
from agent_activity_dialog import AgentActivityDialog
import main_tabs
from main_tabs import MainTabs  # the header tabs [ Projects ] [ AI Map ] and the links between them
import guide_navigation
from skills_page import SkillsPage
from mcp_pages import McpPages
from details_pages import DetailsPages
from info_page import InfoPage
from askai_page import AskAiPage
from rules_window import RulesWindow
try:
    from addons_page import AddonsPage      # the Add-ons page (the plugin's own signed add-ons)
except ImportError:
    class AddonsPage:                       # a build without it: no add-ons, no page
        def addon_update_items(self) -> list:
            return []

        def update_all_addons(self):
            pass
from ui_helpers import (MCP_GLYPHS, MCP_GROUP_GLYPHS, RUN_GLYPHS, SpaceBar, glyph_label,  # noqa: F401
                        TokenChart, monitor_height, pick_cards, short_gpu, short_number, size_text, when)

from window_rules import (AGENT_SPACING, CARD_WIDTH, DETAIL_LABEL_WIDTH, LIST_HEIGHT,  # noqa: F401
                          MODEL_LIST_WIDTH, RIGHT_PAGES, SCREEN_MARGIN, SCROLLER_MIN_HEIGHT,
                          SPLIT_WIDTH, WINDOW_SIZE)
import window_rules


def write_pid_file():
    try:
        pidfile.write()
    except OSError:
        pass


def cleanup_pid():
    try:
        pidfile.remove_if_own()
    except OSError:
        pass


def same_objects(polled, current) -> bool:
    """The poll's copy of a list still holds the very objects of the current one (the inventory was
    not read again meanwhile). A copy is never `is` the list itself."""
    return len(polled) == len(current) and all(a is b for a, b in zip(polled, current))


class AppWindow(Adw.ApplicationWindow):
    """Tells when the compositor gives it another width (Hyprland tiles the window
    without touching GTK's default size; its content may be wider than the window
    while the cards and the map still sit side by side)."""

    def __init__(self, on_width, **kwargs):
        super().__init__(**kwargs)
        self.on_width = on_width
        self.last_width = 0

    def do_size_allocate(self, width, height, baseline):
        Adw.ApplicationWindow.do_size_allocate(self, width, height, baseline)
        if width != self.last_width:
            self.last_width = width
            GLib.idle_add(self.on_width, width)


class AgentsMap(AskAiPage, RulesWindow, TextGuard, PageParts, SettingsPages, ThemeCss, InstallDialog, SetupPage, AddonsPage, DetailsPages, InfoPage, McpPages, SkillsPage, ConnectPage, ConfigureMenu, TrafficPage, SubagentsPage, ModelsPage, SmartCheckPage,
                LlmHelpPage, FirstAgentPage, ProjectsPage, ReportsPage, AgentActivityDialog, MainTabs,
                Adw.Application):
    def __init__(self):
        super().__init__(application_id=desktop.app_id())
        self.window = None
        self.theme = ThemePalette()
        self.style_provider = None
        self.card_w, self.list_h = CARD_WIDTH, LIST_HEIGHT   # fit() makes it fill the screen
        self.scrollers = []        # every page's scroller follows the page height
        self.view = ai_core.last_view() if ai_core.start_view() == "last" else ai_core.start_view()
        self.settings_ready = False
        self.refreshing = set()    # commands whose usage Omarchy is collecting right now
        self.researching = set()   # new agents being looked up on the web (agent_profiles)
        self.asking_tools = set()  # MCP servers being asked for their tools (mcp_tools)
        self.updating_skills = {}  # real SKILL.md path -> what its update is doing (skill_update)
        self.found_mcp = None      # mcp_scan results (None: not scanned in this session)
        self.configured_now = None
        self.scanning_mcp = False
        self.found_skills = None   # skills_scan results
        self.checking_new = False
        self.agent_list = []
        self.inventory = inventory.Inventory()
        self.selection = []        # node ids selected on the map
        self.split = False         # the window is wide enough for the whole map
        self.sessions = {}           # agent command -> terminal_pane.TerminalPane (an agent started here)
        self.agent_infos = {}        # agent command -> its details (plan, limits): batteries, costs, notifications
        self.agent_batteries = {}
        self.limits_seeded = False   # agent_infos read once (by the map, or on a start on Projects)
        self.map_generation = 0      # every collect and map drawing: an older background read is dropped
        # Downloads and installs run on as background jobs when their page is left (jobs.py).
        self.jobs = jobs.Jobs(lambda job: GLib.idle_add(self.job_changed, job))
        self.job_rows = {}           # job id -> (row, detail label, progress bar)
        self.job_layout = None       # (id, state) of the rows built last

    def do_shutdown(self):
        guide_navigation.abandon_read(self)
        self.shutdown_projects()             # closing stops the project agents
        cleanup_pid()
        Adw.Application.do_shutdown(self)

    def do_activate(self):
        if self.window is None:
            self.boot()
            return
        if getattr(self, "booting", False):
            self.window.present()               # started again while it starts: the same window
            return
        self.open()

    def boot(self):
        """The very first moment of a start: the bare window with the start overview, at once. The
        add-ons (their signatures are checked), the pages and the looks at this PC follow after its
        first frame, behind the overview; right after login they can take a while."""
        self.booting = True
        for sig, handler in (
            (signal.SIGUSR1, lambda: (self.toggle(), GLib.SOURCE_CONTINUE)[1]),
            (signal.SIGTERM, lambda: (self.quit(), GLib.SOURCE_REMOVE)[1]),
            (signal.SIGINT, lambda: (self.quit(), GLib.SOURCE_REMOVE)[1]),
            (signal.SIGHUP, lambda: (self.quit(), GLib.SOURCE_REMOVE)[1]),
        ):
            try:
                GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, handler)
            except Exception:
                pass
        self.make_window()
        self.apply_theme_css()
        holder = Gtk.Overlay(child=Gtk.Box(hexpand=True, vexpand=True))
        self.window.set_content(holder)
        self.window.present()
        try:
            self.show_splash(holder)
        except Exception:                     # no overview: the window fills in as it is built
            self.splash_shown = True
        self.after_first_frame(self.finish_boot)

    def finish_boot(self):
        """The add-ons' signatures are checked on a worker thread (an ssh-keygen run each; right after
        login that takes seconds): the window keeps answering the desktop meanwhile, so it never shows
        its "not responding" question while the splash collects. The thread only verifies (it changes
        no table); everything else runs here, after it."""
        def work():
            try:
                verified = addons.verify_all() if addons is not None else None
            except Exception:
                verified = None             # load_addons checks them again (on this thread)
            GLib.idle_add(lambda: self.build_after_boot_safe(verified) and False)

        try:
            try:
                ai_core.migrate_settings()
            except OSError:
                pass
            try:
                threading.Thread(target=work, daemon=True).start()
            except RuntimeError:            # no thread to be had: checked here, as before 2.4.1
                self.build_after_boot_safe(None)
        except Exception:
            # As build_after_boot_safe: say why and end, rather than stay a window that never fills in.
            traceback.print_exc()
            self.booting = False
            self.quit()

    def build_after_boot_safe(self, verified=None):
        try:
            self.build_after_boot(verified)
        except Exception:
            # A half-built window cannot be used: say why and end, rather than stay a window
            # that never fills in (the next start tries again).
            traceback.print_exc()
            self.booting = False
            self.quit()

    def build_after_boot(self, verified=None):
        # Every load during this build (also enable_found_addons' look at what is installed) uses the
        # one check made on the worker thread; later loads check the signatures again.
        self.boot_verified = verified
        try:
            self.build_after_boot_with_addons()
        finally:
            self.boot_verified = None

    def build_after_boot_with_addons(self):
        self.load_addons()
        stored = ai_core.load_settings()
        # An update from the plugin before add-ons (its agents and LLMs were built in; it never wrote
        # addons_enabled): setup counts as done, so its map stays as it was instead of the welcome page.
        upgraded = bool(stored) and "addons_enabled" not in stored
        if upgraded:
            ai_core.update_settings(setup_done=True)
        if (upgraded or ai_core.setting("setup_done")) and hasattr(self, "enable_found_addons"):
            # What was installed since is on the map (Maprisma task 055).
            self.enable_found_addons(reload=False)
        shown = getattr(self, "splash", None)
        holder = shown.widget.get_parent() if shown is not None else None
        if isinstance(holder, Gtk.Overlay):
            holder.remove_overlay(shown.widget)       # moves over the built window's cards and map
        self.build_window()
        if shown is not None and not shown.gone and shown.widget.get_parent() is None:
            self.card_frame.add_overlay(shown.widget)
        self.hold()  # Keep the singleton alive while its popup is hidden.
        self.watch_theme()
        write_pid_file()
        if hasattr(self, "setup_needed") and self.setup_needed():
            self.setup_pending = True           # a fresh start: pick what goes on the map (open_content)
        self.booting = False
        self.fit()
        self.first_open_content()

    # --- add-ons (the plugin's own addons/, signed, data only) --------------------------------

    def load_addons(self, verified=None):
        """Verify every add-on found and load the ones switched on (Settings keeps the list).
        verified: addons.verify_all's result, made on a worker thread at the start."""
        self.addons = []
        if addons is None:
            return
        enabled = ai_core.setting("addons_enabled")
        if verified is None:
            verified = getattr(self, "boot_verified", None)
        try:
            self.addons = addons.load_all(set(e for e in enabled if isinstance(e, str)) if isinstance(enabled, list)
                                          else set(), verified=verified)
        except Exception:               # never keep the app from starting
            self.addons = []

    def reload_addons(self):
        """After an add-on was installed, switched on or off, updated or removed: load them again and
        show their agents, providers, sections and cards everywhere, without a restart."""
        self.load_addons()
        old = self.stack.get_child_by_name("help")
        if old is not None:
            self.stack.remove(old)
        self.stack.add_named(self.build_help_page(), "help")      # Help cards come from add-ons too
        self.collect()
        self.refresh_overview()
        self.refresh_map()
        self.look_for_addons()          # what is still missing (from the cached catalog)

    def look_for_addons(self):
        """In the background: the signed add-on catalog (cached, read again every few hours) and its
        detect hints (read-only) → add-ons whose agent or provider is on this PC but not shown yet:
        a hint line, a card on Setup, "Suggested for this PC" on the Add-ons page."""
        if addons is None or getattr(self, "addons_looking", False):
            return
        self.addons_looking = True
        import addon_store

        def work():
            try:
                entries = addon_store.catalog(addon_store.online())
                return entries, {e.id for e in entries if e.kind in ("agent", "provider") and addon_store.present(e)}
            except Exception:
                return [], set()

        def done(found):
            entries, present = found
            self.addons_looking = False
            installed = {a.id: a for a in self.addons}
            suggestions = []
            for entry in entries:
                addon = installed.get(entry.id)
                if entry.id in present and (addon is None or addon.state == "verified"):
                    suggestions.append((entry, "off" if addon is not None else "new"))
            changed = [(e.id, s) for e, s in suggestions] != [(e.id, s) for e, s in
                                                              getattr(self, "addon_suggestions", [])]
            self.addon_suggestions = suggestions
            had_updates = {i.id for i in self.addon_update_items()}
            self.addons_entries = entries
            changed = changed or {i.id for i in self.addon_update_items()} != had_updates   # "Add-on updates ready"
            if changed:
                self.refresh_overview()
                self.refresh_map()
            return False

        threading.Thread(target=lambda: GLib.idle_add(done, work()), daemon=True).start()

    def addon_hooks(self, kind: str) -> list:
        return list(getattr(addon_api.HOOKS, kind)) if addon_api is not None else []

    # --- window ----------------------------------------------------------------

    def make_window(self):
        """The window itself, still empty (boot shows it with the start overview)."""
        settings = Gtk.Settings.get_default()
        if settings is not None:
            settings.set_property("gtk-enable-primary-paste", False)
        # The app's own icon from data/icons when no package put it into the icon theme
        # (the AppImage, a source checkout): window, welcome page and About find it by name.
        own_icons = Path(__file__).resolve().parent / "data/icons"
        if own_icons.is_dir():
            Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(str(own_icons))
        window = AppWindow(self.width_changed, application=self)
        window.set_decorated(desktop.decorated())       # Omarchy: Hyprland draws the border, the header is our own
        desktop.attach_window(window)
        window.set_title(desktop.app_name())
        window.set_name("aiagentsmap-window")
        window.set_icon_name(desktop.app_id())
        size = ai_core.setting("window_size")
        if isinstance(size, list) and len(size) == 2 and all(isinstance(v, int) and 400 <= v <= 10000 for v in size):
            window.set_default_size(*size)
        else:
            window.set_default_size(*WINDOW_SIZE)
        window.set_size_request(ai_core.MIN_WINDOW_SIZE[0], ai_core.MIN_WINDOW_SIZE[1] + 200)
        # Closing hides it: the process stays, with any agent running in it.
        window.connect("close-request", lambda *_: (self.close(), True)[1])
        # A click on the bar icon can take the focus just before the toggle arrives: remember
        # when the window was last in front, so that click still hides it.
        self.left_front = 0.0
        window.connect("notify::is-active", lambda w, _p: self.on_active_changed(w.is_active()))
        self.window = window

    def sync_activity_pause(self):
        paused = (ai_core.setting("map_scan_interval") == 0 or
                  (ai_core.setting("map_scan_pause_unfocused") and not self.window.is_active()))
        if hasattr(self, "side_map") and self.side_map.activity_paused != paused:
            self.side_map.activity_paused = paused
            self.side_map.queue_draw()

    def on_active_changed(self, active: bool):
        self.sync_activity_pause()
        if not active:
            self.left_front = time.monotonic()
        elif hasattr(self, "projects_refocused"):
            self.projects_refocused()            # back in front: the board looks at agents and LLMs again

    def build_window(self):
        if self.window is None:
            self.make_window()
        window = self.window

        # The cards beside the map need room: the card follows its own width.
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP, hexpand=True, vexpand=True)
        card.add_css_class("am-card")
        frame = Gtk.Overlay()
        frame.set_child(card)
        # The content's minimum width (cards + map) must not become the window's: Hyprland may
        # tile it narrower, and only then does the window learn its real width (and drop the map).
        holder = Gtk.ScrolledWindow()
        holder.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.NEVER)
        holder.set_child(frame)
        # Notes, Undo and questions as libadwaita toasts, over the whole window.
        self.toasts = Adw.ToastOverlay(child=holder)
        self.current_toast = None
        self.card = card
        self.card_frame = frame

        header = self.build_header()
        if desktop.decorated():
            # Other desktops: the header row is the header bar's content, beside the window buttons.
            # Our own header row instead of Adw.HeaderBar: a header bar centres its title widget, so the
            # icon and title would not line up with the page (AI SETUP) at the card's 17 px. The handle
            # drags and double-click maximizes like a title bar; the desktop's buttons sit at the right.
            # On a tiling desktop (Hyprland) a plain row: dragging a title bar there only floats the window.
            bar = Gtk.WindowHandle() if desktop.header_moves_window() else Gtk.Box()
            bar.add_css_class("am-headerbar")
            row = Gtk.Box(spacing=8)
            row.add_css_class("am-header-row")
            row.set_hexpand(True)
            header.set_hexpand(True)
            row.append(self.header_clipper(header))
            row.append(Gtk.WindowControls(side=Gtk.PackType.END))
            bar.set_child(row) if isinstance(bar, Gtk.WindowHandle) else bar.append(row)
            toolbar = Adw.ToolbarView()
            toolbar.add_top_bar(bar)
            toolbar.set_content(self.toasts)
            window.set_content(toolbar)
        else:
            window.set_content(self.toasts)
            card.append(self.header_clipper(header))
        # Reordering the header's symbols (right mouse button) on the window itself: a window's
        # capture phase comes before everything in it, also the title bar's own move and right-click
        # (on Wayland they would take the press first, move the window and Hyprland floats it).
        self.attach_header_drag(window)

        stack = Gtk.Stack()
        stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        stack.set_transition_duration(140)
        stack.set_interpolate_size(False)
        # Each page as wide as it needs: in a narrow window the Projects board is not held at the map's
        # width (its own narrow layouts take over; the map scrolls sideways as before).
        stack.set_hhomogeneous(False)
        stack.set_vhomogeneous(True)
        stack.add_named(self.build_main_page(), "main")
        self.discover = DiscoverPage(self)
        stack.add_named(self.discover.widget, "discover")
        stack.add_named(self.build_settings_page(), "settings")
        stack.add_named(self.build_help_page(), "help")
        stack.add_named(self.build_info_page(), "info")     # the author's other Omarchy plugins
        stack.add_named(self.build_reorganize_page(), "reorganize")
        stack.add_named(self.build_setup_page(), "setup")
        stack.add_named(self.build_reports_page(), "reports")   # Reports (tasks 075/076)
        if hasattr(self, "build_addons_page"):
            stack.add_named(self.build_addons_page(), "addons")
        stack.add_named(self.build_projects_page(), "projects")    # the Projects tab (main_tabs.py)
        self.projects_header.set_visible(False)    # its interim Back row: the header's tabs lead away
        self.projects_map_fix = self.map_fix_link             # Fix on map (task 092)
        self.projects_show_on_map = self.show_on_map_link     # Show on map (task 091)
        # Details and the pages that change something open right of the cards, where the map is.
        right = self.right_stack
        right.add_named(self.build_connect_page(), "connect")
        right.add_named(self.build_install_page(), "install")
        right.add_named(self.build_models_page(), "models")
        right.add_named(self.build_provider_config_page(), "providerconfig")
        right.add_named(self.build_mcp_page(), "mcp")
        right.add_named(self.build_add_mcp_page(), "addmcp")
        right.add_named(self.build_add_skills_page(), "addskills")
        right.add_named(self.build_status_page(), "status")
        right.add_named(self.build_health_page(), "health")
        right.add_named(self.build_traffic_page(), "traffic")
        right.add_named(self.build_subagents_page(), "subagents")
        right.add_named(self.build_smart_check_page(), "smartcheck")
        right.add_named(self.build_askai_page(), "askai")          # Ask AI (Maprisma's smart card)
        right.add_named(self.build_first_agent_page(), "firstagent")
        right.connect("notify::visible-child-name", lambda *_: (self.follow_tab(), self.update_header()))
        self.guard_text_fields_in(window)
        stack.connect("notify::visible-child-name", lambda *_: (self.follow_tab(), self.update_header(),
                                                                self.on_setup_shown()))
        card.append(stack)
        self.stack = stack

        # Capture phase: a focused control must not see Esc/Backspace first.
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.on_key)
        keys.connect("key-released", self.on_key_released)
        window.add_controller(keys)

        self.fit()
        self.apply_theme_css()
        start, self.view = self.view, "main"
        self.show_view(start, save=False)
        self.render_jobs()            # downloads a previous run left unfinished: Continue / Discard

    def build_header(self) -> Gtk.Widget:
        header = Gtk.Box(spacing=8)
        self.header = header
        # Show or hide the cards beside the map (Overview, wide screens only).
        # The app's icon before the title (the window buttons do not show it with every layout).
        display = Gdk.Display.get_default()
        if display is not None and Gtk.IconTheme.get_for_display(display).has_icon(desktop.app_id()):
            icon = Gtk.Image.new_from_icon_name(desktop.app_id())
            icon.set_pixel_size(22)
            icon.set_valign(Gtk.Align.CENTER)
            header.append(icon)
            self.header_icon = icon
        title = Gtk.Label(label=desktop.app_name(), xalign=0)     # the app's own name (Asterism, AI Agents Map)
        title.add_css_class("am-title")
        title.set_ellipsize(Pango.EllipsizeMode.END)
        title.set_max_width_chars(30)
        title.set_width_chars(12)          # in a header bar beside the window buttons: not just "…"
        header.append(title)
        self.title_label = title
        # As in Maprisma's header (main.dart, task 086): the tabs [ Projects ] [ AI Map ] after the title
        # (Ctrl+1, Ctrl+2), then status · Ask AI · legend (only on the map) · Reports · Help · Settings ·
        # Refresh at the right, plain symbols without frames.
        header.append(self.build_main_tabs())
        header.append(Gtk.Box(hexpand=True))     # the room between the tabs and the buttons (they keep right)
        self.view_buttons = {}

        def symbol(icon: str, tip: str, clicked=None, button=None):
            button = button or Gtk.Button(valign=Gtk.Align.CENTER)
            if isinstance(button, Gtk.MenuButton):
                button.set_icon_name(icon)
            else:
                button.set_child(Gtk.Image.new_from_icon_name(icon))
            button.set_tooltip_text(tip)
            for css in ("flat", "am-header-btn", "am-plain-btn"):
                button.add_css_class(css)
            if clicked is not None:
                button.connect("clicked", lambda *_: clicked())
            header.append(button)
            return button

        # The state of the setup (health.check): green when all is fine, yellow for tips and updates, red
        # when something needs fixing; opens the list (Maprisma: SmartStatusIcon).
        self.problem_button = symbol("object-select-symbolic", _("All fine"),
                                     lambda: self.to_map_first(self.open_health))
        self.problem_button.set_visible(False)
        # Ask AI (✦, Maprisma's smart card): one request about the whole setup, answered by an agent; from
        # Projects through the open project's guard to the AI Map first.
        self.smartcheck_button = symbol("am-smartcheck-symbolic", _("Ask AI"),
                                        lambda: self.to_map_first(self.open_ask_ai))
        self.smartcheck_button.set_visible(False)
        # The legend: what the map's dots, lines and marks mean.
        self.legend_button = symbol("help-about-symbolic", _("What the marks mean"), lambda: self.open_legend())
        # Network traffic and add-ons have no header symbol (as in Maprisma): an agent's traffic mark on the
        # map opens its traffic, the add-ons are in Settings and on each column's Expand.
        self.traffic_button = None
        self.addons_button = None
        self.info_button = None             # the author's other plugins: on the Help page
        # Reports (tasks 075/076): the activity log, topic reports and the report library.
        self.reports_button = symbol("x-office-document-symbolic", _("Reports"),
                                     lambda: None if self.page_name() == "reports"
                                     else self.after_leaving(self.open_reports))
        self.help_button = symbol("help-browser-symbolic", _("Help (F1)"), lambda: self.after_leaving(self.open_help))
        self.settings_button = symbol("emblem-system-symbolic", _("Settings"),
                                      lambda: self.after_leaving(self.open_settings))
        # Refresh (F5): look at the PC again, as on start (reload_setup); the map and the board follow.
        self.refresh_button = symbol("view-refresh-symbolic",
                                     _("Refresh") + " (F5) — " + _("Look again at what is on this PC (F5)").replace(" (F5)", ""),
                                     lambda: self.refresh_everything())
        # A narrow window (Maprisma's _headerActions(narrow), task 086): Reports, Help, Settings and Refresh
        # move into More, so the tabs and the other symbols never get cut off.
        self.header_more = self.build_header_more()
        header.append(self.header_more)
        self.setup_header_order(header)
        self.header_narrow = None
        self.header_level = None
        # The header's content or its room changes (counts, the status, the legend, a resize): check again.
        child = header.get_first_child()
        while child is not None:
            child.connect("notify::visible", lambda widget, _p: self.header_child_changed(widget))
            child = child.get_next_sibling()
        header.connect("map", self.queue_header_layout)
        return header

    HEADER_NARROW = 760              # Maprisma: below this width the header's page actions live in More

    def header_clipper(self, header) -> Gtk.Widget:
        """The header row's holder: its full width never becomes the window's minimum (a tiled or narrow
        window can be narrower; then update_header_layout moves the page actions into More)."""
        clip = Gtk.ScrolledWindow(hexpand=True, propagate_natural_height=True, propagate_natural_width=True)
        clip.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.NEVER)
        clip.set_child(header)
        clip.get_hadjustment().connect("notify::page-size", self.queue_header_layout)   # its room changed
        self.header_clip = clip
        return clip
    MORE_ITEMS = ("reports", "help", "settings", "refresh")

    def discover_button(self):
        button = Gtk.Button(label="Discover", tooltip_text="Find tools and skills")
        button.add_css_class("am-small-btn")
        button.connect("clicked", lambda *_: self.open_discover())
        return button

    def open_discover(self):
        self.after_leaving(self.discover.open)

    def build_header_more(self) -> Gtk.MenuButton:
        more = Gtk.MenuButton(icon_name="view-more-symbolic", valign=Gtk.Align.CENTER, tooltip_text=_("More"))
        for css in ("flat", "am-header-btn", "am-plain-btn"):
            more.add_css_class(css)
        popover = Gtk.Popover()
        menu = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.header_more_items = {}
        for key, label, action in (
                ("live", _("Live agents") + "   Ctrl+Shift+L", lambda: self.to_map_first(lambda: live_agents.live(self))),
                ("columns", _("Map columns"), lambda: self.to_map_first(self.side_map.header_controls.overview)),
                ("context", _("Context usage"), lambda: self.to_map_first(lambda: live_agents.context(self))),
                ("discover", "Discover", lambda: self.open_discover()),
                ("reports", _("Reports"), lambda: None if self.page_name() == "reports"
                 else self.after_leaving(self.open_reports)),
                ("help", _("Help (F1)"), lambda: self.after_leaving(self.open_help)),
                ("settings", _("Settings"), lambda: self.after_leaving(self.open_settings)),
                ("refresh", _("Refresh"), lambda: self.refresh_everything()),
                ("legend", _("What the marks mean"), lambda: self.open_legend()),
                ("ask", _("Ask AI"), lambda: self.to_map_first(self.open_ask_ai))):
            item = Gtk.Button(label=label)
            item.add_css_class("flat")
            item.get_child().set_xalign(0)
            item.connect("clicked", lambda _b, run=action: (popover.popdown(), run()))
            menu.append(item)
            self.header_more_items[key] = item
        self.header_more_items["legend"].set_visible(False)     # only when the legend itself has no room
        self.header_more_items["ask"].set_visible(False)        # only when Ask AI itself has no room
        popover.set_child(menu)
        more.set_popover(popover)
        return more

    # The header's levels, from the full row down (Maprisma's _headerActions(narrow), task 086):
    # 0 every symbol; 1 Reports, Help, Settings and Refresh in More, the title shortened; 2 also no app icon
    # and title (Maprisma's header has none); 3 the legend in More too; 4 Ask AI in More too (the smallest
    # windows: the tabs, the status and More always stay).
    HEADER_LEVELS = 5

    def header_child_shown(self, child, level: int) -> bool:
        """Whether a header child shows at that level (problem and Ask AI keep their own visibility)."""
        if child is getattr(self, "header_drop", None):
            return False
        if child is getattr(self, "header_icon", None) or child is getattr(self, "title_label", None):
            return level < 2
        if child is getattr(self, "header_more", None):
            return True
        if child is getattr(self, "legend_button", None):
            return getattr(self, "main_tab", "map") == "map" and level < 3
        if any(child is getattr(self, f"{key}_button", None) for key in self.MORE_ITEMS):
            return level == 0
        if child is getattr(self, "smartcheck_button", None):
            return self.header_wanted(child) and level < 4
        if child is getattr(self, "problem_button", None):
            return self.header_wanted(child)
        return True

    def header_wanted(self, child) -> bool:
        """Whether the status or Ask AI symbol should show, as their own code last set it (the layout's
        own hiding does not count)."""
        return getattr(self, "header_wants", {}).get(child, child.get_visible())

    def header_child_changed(self, _child):
        if not getattr(self, "header_layout_busy", False):
            self.queue_header_layout()

    def set_header_wanted(self, widget, on: bool):
        """The status or Ask AI symbol wanted or not by its own code; whether it shows is the layout's
        (Ask AI moves into More in the smallest windows)."""
        if not hasattr(self, "header_wants"):
            self.header_wants = {}
        self.header_wants[widget] = bool(on)
        allowed = widget is not getattr(self, "smartcheck_button", None) or (getattr(self, "header_level", 0) or 0) < 4
        self.header_layout_busy = True
        try:
            widget.set_visible(bool(on) and allowed)
        finally:
            self.header_layout_busy = False
        self.queue_header_layout()

    def header_need(self, level: int) -> int:
        """The least width the header row needs at a level, from its children's own least widths
        (measured whether shown or not), so it never depends on what is shown right now."""
        header = self.header
        total, count = 0, 0
        child = header.get_first_child()
        while child is not None:
            if self.header_child_shown(child, level):
                if child is getattr(self, "title_label", None):
                    width = self.header_title_width(12 if level == 0 else 1)
                else:
                    width = self.header_child_width(child)
                total += width
                count += 1
            child = child.get_next_sibling()
        return int(total + header.get_spacing() * max(0, count - 1) + 0.5)

    def header_title_width(self, chars: int) -> int:
        """The title's real least width with `chars` characters before its ellipsis (GTK counts digit and
        ellipsis widths too, so an estimate from the average character width is too small)."""
        label = self.title_label
        busy, old = getattr(self, "header_layout_busy", False), label.get_width_chars()
        shown = label.get_visible()
        self.header_layout_busy = True
        try:
            label.set_width_chars(chars)
            label.set_visible(True)
            return label.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        finally:
            label.set_width_chars(old)
            label.set_visible(shown)
            self.header_layout_busy = busy

    def header_child_width(self, child) -> int:
        """A header child's least width as it would be shown: GTK measures a hidden widget as 0, so one
        the layout hid (Reports, Help, Settings, Refresh, the legend, Ask AI, More) is shown for the moment
        of the measurement, under the layout's own guard (no re-check, nothing drawn in between)."""
        if child.get_visible():
            return child.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        busy = getattr(self, "header_layout_busy", False)
        self.header_layout_busy = True
        try:
            child.set_visible(True)
            return child.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        finally:
            child.set_visible(False)
            self.header_layout_busy = busy

    def queue_header_layout(self, *_args):
        """Once per main-loop turn: after the header's content or its room changed."""
        if not getattr(self, "header_layout_queued", False) and getattr(self, "header", None) is not None:
            self.header_layout_queued = True
            GLib.idle_add(self.run_header_layout)

    def run_header_layout(self):
        self.header_layout_queued = False
        self.update_header_layout()
        return False

    def update_header_layout(self):
        """Wide: every header symbol in the row (and draggable). Narrower: the lowest level whose row fits
        the room the header has (also re-checked when the counts, the status or the legend change), and
        at least level 1 below 760 px."""
        if getattr(self, "header", None) is None:
            return
        width = self.window.get_width() if getattr(self, "window", None) is not None else 0
        clip = getattr(self, "header_clip", None)
        room = clip.get_width() if clip is not None and clip.get_mapped() else 0
        level = 1 if 0 < width < self.HEADER_NARROW else 0
        if room > 0:
            while level < self.HEADER_LEVELS - 1 and self.header_need(level) > room:
                level += 1
        self.header_level = level
        self.header_narrow = level >= 1
        self.header_layout_busy = True
        try:
            for key in self.MORE_ITEMS:
                button = getattr(self, f"{key}_button", None)
                if button is not None:
                    button.set_visible(level == 0)
            more = getattr(self, "header_more", None)
            if more is not None:
                more.set_visible(True)
                for key in self.MORE_ITEMS:
                    self.header_more_items[key].set_visible(level >= 1)
            on_map = getattr(self, "main_tab", "map") == "map"
            if getattr(self, "legend_button", None) is not None:
                self.legend_button.set_visible(on_map and level < 3)
            items = getattr(self, "header_more_items", None) or {}
            if items.get("legend") is not None:
                items["legend"].set_visible(on_map and level >= 3)
            ask = getattr(self, "smartcheck_button", None)
            if ask is not None:
                wanted = self.header_wanted(ask)
                ask.set_visible(wanted and level < 4)
                if items.get("ask") is not None:
                    items["ask"].set_visible(wanted and level >= 4)
            for widget in (getattr(self, "header_icon", None), getattr(self, "title_label", None)):
                if widget is not None:
                    widget.set_visible(level < 2)
            title = getattr(self, "title_label", None)
            if title is not None:
                title.set_width_chars(12 if level == 0 else 1)      # ellipsized: the tabs keep their room
        finally:
            self.header_layout_busy = False

    # The header's symbols in the user's order: hold the left mouse button on one and drag it.
    HEADER_ITEMS = ("problem", "smartcheck", "legend", "reports", "help", "settings", "refresh")   # Maprisma's order

    def refresh_everything(self):
        """The header's Refresh: the PC looked at again; on Projects the board is read again too."""
        self.reload_setup()
        if self.page_name() == "projects":
            self.projects_refresh()

    def header_items(self) -> dict:
        found = {key: getattr(self, f"{key}_button", None) for key in self.HEADER_ITEMS}
        return {key: widget for key, widget in found.items() if widget is not None}

    def setup_header_order(self, header):
        items = self.header_items()
        for key, widget in items.items():
            widget.header_key = key
        self.apply_header_order()
        self.header_drag = None
        self.header_dragging = False
        # The drop bar: where a dragged symbol will go (shown only while dragging).
        self.header_drop = Gtk.Box(visible=False, valign=Gtk.Align.CENTER)
        self.header_drop.add_css_class("am-header-drop")
        header.append(self.header_drop)

    def attach_header_drag(self, widget):
        """Moving a header symbol: hold the left mouse button on it and drag it sideways. On the
        window, in the capture phase, so it sees the press before the symbol's own click; it only
        takes the press once the pointer has moved (a plain click stays the symbol's click)."""
        drag = Gtk.GestureDrag(button=Gdk.BUTTON_PRIMARY)
        drag.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        drag.connect("drag-begin", self.on_header_drag_begin)
        drag.connect("drag-update", self.on_header_drag_update)
        drag.connect("drag-end", self.on_header_drag_end)
        drag.connect("cancel", self.on_header_drag_cancel)
        widget.add_controller(drag)

    def to_header(self, gesture, x: float, y: float) -> tuple[float, float]:
        """A gesture's point in the header row's coordinates."""
        widget = gesture.get_widget()
        if widget is self.header:
            return x, y
        point = widget.translate_coordinates(self.header, x, y)     # (x, y), or None when unrelated
        return (point[-2], point[-1]) if point else (x, y)

    def apply_header_order(self):
        """The saved order (setting header_order); symbols not in it keep their place after it."""
        items = self.header_items()
        saved = ai_core.setting("header_order")
        order = [k for k in saved if k in items] if isinstance(saved, list) else []
        # A symbol not in the saved order (new in this version): after the one it follows by default.
        for number, key in enumerate(self.HEADER_ITEMS):
            if key in items and key not in order:
                before = [k for k in self.HEADER_ITEMS[:number] if k in order]
                order.insert(order.index(before[-1]) + 1 if before else 0, key)
        first = min(items.values(), key=self.header_position)
        anchor = first.get_prev_sibling()
        for key in order:
            self.header.reorder_child_after(items[key], anchor)
            anchor = items[key]

    def header_position(self, widget) -> int:
        position, child = 0, self.header.get_first_child()
        while child is not None and child is not widget:
            position, child = position + 1, child.get_next_sibling()
        return position

    def header_item_at(self, x: float, y: float):
        """The header symbol at (x, y) in the header row's coordinates, else None."""
        for widget in self.header_items().values():
            if not widget.get_visible():
                continue
            ok, bounds = widget.compute_bounds(self.header)
            if ok and bounds.get_x() <= x <= bounds.get_x() + bounds.get_width() \
                    and bounds.get_y() - 4 <= y <= bounds.get_y() + bounds.get_height() + 4:
                return widget
        return None

    def on_header_drag_begin(self, gesture, x, y):
        x, y = self.to_header(gesture, x, y)
        widget = self.header_item_at(x, y)
        if widget is None:
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        self.header_drag = (widget, x)          # taken once it moves (on_header_drag_update)
        self.header_dragging = False

    def on_header_drag_update(self, gesture, dx, _dy):
        """While dragging, the symbols stay; a bar (header_drop) shows where it will go: before the
        first symbol whose middle is right of the pointer, else after the last."""
        if self.header_drag is None:
            return
        widget, start = self.header_drag
        if not self.header_dragging:
            if abs(dx) < 8:
                return                          # still a click
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)    # the symbol's click does not fire now
            self.header_dragging = True
            widget.add_css_class("am-header-moving")
            self.header.set_cursor_from_name("grabbing")
        x = start + dx
        others = sorted((w for w in self.header_items().values() if w.get_visible() and w is not widget),
                        key=self.header_position)
        before = None
        for other in others:
            ok, bounds = other.compute_bounds(self.header)
            if ok and x < bounds.get_x() + bounds.get_width() / 2:
                before = other
                break
        # Where it is now: no bar (letting go there changes nothing).
        own_next = next((w for w in others if self.header_position(w) > self.header_position(widget)), None)
        if before is own_next:
            self.header_drop.set_visible(False)
            return
        anchor = (before.get_prev_sibling() if before is not None else others[-1]) if others else widget
        if anchor is self.header_drop:
            anchor = self.header_drop.get_prev_sibling()
        if self.header_drop.get_prev_sibling() is not anchor:
            self.header.reorder_child_after(self.header_drop, anchor)
        self.header_drop.set_visible(True)

    def on_header_drag_cancel(self, _gesture, _sequence):
        """Another gesture took the press: nothing moves."""
        if self.header_drag is None:
            return
        widget, _start = self.header_drag
        self.header_drag = None
        self.header_drop.set_visible(False)
        widget.remove_css_class("am-header-moving")
        self.header.set_cursor_from_name(None)

    def on_header_drag_end(self, _gesture, _dx, _dy):
        """Let go: the symbol takes the bar's place."""
        if self.header_drag is None:
            return
        widget, _start = self.header_drag
        self.header_drag = None
        if not self.header_dragging:
            return                              # a click: the symbol's own
        widget.remove_css_class("am-header-moving")
        self.header.set_cursor_from_name(None)
        if not self.header_drop.get_visible():
            return
        self.header.reorder_child_after(widget, self.header_drop)
        self.header_drop.set_visible(False)
        order = [w.header_key for w in sorted(self.header_items().values(), key=self.header_position)]
        self.save_setting(header_order=order)

    def open_legend(self):
        """The legend in a window of its own, as Maprisma's dialog "What the marks mean" (Esc closes it)."""
        popover = self.legend_popover()
        content = popover.get_child()
        popover.set_child(None)
        window = Gtk.Window(title=_("What the marks mean"), transient_for=self.window, modal=True,
                            default_width=560, default_height=min(760, max(400, self.window.get_height() - 80)))
        scroller = Gtk.ScrolledWindow(vexpand=True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        content.set_margin_start(18)
        content.set_margin_end(18)
        content.set_margin_top(12)
        content.set_margin_bottom(18)
        scroller.set_child(content)
        window.set_child(scroller)
        window.add_css_class("am-card")
        popover.popdown = window.close            # its "Help" link closes the window, as it closed the popover
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda _c, key, _code, _state: (window.close(), True)[1]
                     if key == Gdk.KEY_Escape else False)
        window.add_controller(keys)
        window.present()

    def legend_popover(self) -> Gtk.Popover:
        """The legend: every dot, line and mark of the map, drawn as there, with what it means."""
        colors = lambda name, alpha=1.0: self.side_map.color(name, alpha)
        sections = [
            (_("Boxes"), [
                ("dot:green", _("Running")),
                ("dot:yellow", _("Installed, not running")),
                ("dot:muted", _("Not installed")),
                ("ring", _("A local LLM server generating right now")),
                ("model:loaded", _("Model loaded in GPU memory")),
                ("model:outside", _("Model in use by an app that is not on the map (its name in the box)")),
                ("model:loading", _("Model loading")),
                ("model:sleeping", _("Model asleep: listed, GPU memory free")),
                ("check", _("Selected (Shift + click selects more)")),
                ("traffic:moving", _("A running agent's network traffic: lit while it sends or receives; "
                                     "click it for its network statistics")),
            ]),
            (_("Lines"), [
                ("line:active", _("In use now: light flows while the agent works")),
                ("line:outside", _("Used by an app that is not on the map: light flows from the local LLM to its model "
                                   "(the app is named in the local LLM's menu and details)")),
                ("line:uses", _("The agent uses this provider")),
                ("line:available", _("Set up, but not in use")),
                ("line:serves", _("A provider or server offers this model")),
                ("line:models", _("Agents use different models of one local LLM: it keeps them loaded at once, "
                                  "or swaps them (see the warnings)")),
                ("line:loaded", _("The provider has this model loaded in GPU memory; no agent uses it now")),
                ("line:mcp", _("MCP server connected to the agent")),
                ("line:skills", _("The agent's skills")),
                ("line:collab", _("Agents working together: one started one or more others and hands them work "
                                  "(e.g. Claude Code asking Codex and Pi); the agents it uses and their lines to "
                                  "provider and model take this colour; light flows while they work")),
                ("line:error", _("Does not work: click the line for hints")),
                ("line:warning", _("Works with warnings: click the line for hints")),
            ]),
        ]
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(8)
        box.set_margin_bottom(8)
        box.set_margin_start(12)
        box.set_margin_end(12)
        for heading, rows in sections:
            title = Gtk.Label(label=heading.upper(), xalign=0)
            title.add_css_class("am-section-title")
            title.set_margin_top(4)
            box.append(title)
            for sample, text in rows:
                line = Gtk.Box(spacing=12)
                line.append(LegendSample(colors, sample))
                label = Gtk.Label(label=text, xalign=0, wrap=True, max_width_chars=44)
                label.add_css_class("am-legend-text")
                line.append(label)
                box.append(line)
        order = Gtk.Label(label=_("Hold the left mouse button on a symbol in the header and drag it sideways to move it."),
                          xalign=0, wrap=True, max_width_chars=50)
        order.add_css_class("am-hint")
        order.set_margin_top(6)
        box.append(order)
        more = Gtk.Label(label=_("A column heading such as “Models (3/5) ▾”: some boxes are hidden; click it to choose."),
                         xalign=0, wrap=True, max_width_chars=50)
        more.add_css_class("am-hint")
        more.set_margin_top(6)
        box.append(more)
        popover = Gtk.Popover()

        def to_help(*_):
            popover.popdown()
            self.open_help()
        help_link = Gtk.Button(label=_("More in the Help (F1)"))
        help_link.add_css_class("flat")
        help_link.add_css_class("am-legend-help")
        help_link.set_halign(Gtk.Align.START)
        help_link.connect("clicked", to_help)
        box.append(help_link)
        # The popover is its own surface: the window's keys (F1) don't reach it while it is open.
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda _c, keyval, *_: keyval == Gdk.KEY_F1 and (to_help() or True))
        popover.add_controller(keys)
        popover.set_child(box)
        return popover

    def page_scroller(self, child: Gtk.Widget, bar_room: bool = True) -> Gtk.ScrolledWindow:
        """bar_room: keep the right edge free for the scroll bar, which overlays the content
        (it covered the cards' ▾ in the narrow window)."""
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        if bar_room:
            child.set_margin_end(max(child.get_margin_end(), 14))
        scroller.set_child(child)
        self.scrollers.append(scroller)
        return scroller

    def empty_state(self, icon: str, title: str, hint: str) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP)
        box.set_valign(Gtk.Align.CENTER)
        box.set_vexpand(True)
        image = Gtk.Image.new_from_icon_name(icon)
        image.set_pixel_size(48)
        image.add_css_class("am-empty-icon")
        box.append(image)
        heading = Gtk.Label(label=title, wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=40)
        heading.add_css_class("am-empty-title")
        box.append(heading)
        text = Gtk.Label(label=hint, wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=40)
        text.add_css_class("am-hint")
        box.append(text)
        return box

    def build_main_page(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP)
        # Only while the map is in view: the pages opened in its place have a header of their own.
        self.map_heading = None              # no heading over the map (as in Maprisma)
        # Downloads and installs running in the background (or interrupted): one line each.
        self.jobs_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.jobs_box.add_css_class("am-jobs")
        self.jobs_box.set_visible(False)
        page.append(self.jobs_box)
        self.map_empty = False
        # Above the map: an empty Asterism's welcome, and the hints (new on this PC, new versions…).
        self.empty_area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, visible=False)
        page.append(self.empty_area)
        self.hint_area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP_TIGHT, visible=False)
        self.hint_area.add_css_class("am-hint-area")      # shown on the problem page (build_health_page)
        self.health_report = None
        self.health_running = False
        body = Gtk.Box(spacing=0)
        # The map, the whole width (Setup has a card for everything on it).
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP, hexpand=True)
        side.add_css_class("am-map-pane")
        self.gpu_line = self.build_gpu_line()
        # GPU memory and activity in a card that folds (open until folded; folded, its line keeps
        # the numbers: "1.5 of 24.0 GB in use · 18 %").
        self.gpu_card = self.group_card(side, "map-gpu", _("GPU"), default_open=True)
        self.gpu_card.append(self.gpu_line)
        # The software that drives it (ROCm, Vulkan, CUDA, PyTorch), with optional installs (gpu_stack).
        self.gpu_software = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP_TIGHT)
        self.gpu_card.append(self.gpu_software)
        self.gpu_line.set_visible(True)                    # the card shows or hides now
        self.gpu_card.group_card.set_visible(False)        # until the first reading has a card
        # One row above the map, as in Maprisma: what is selected (only then) on the left; the columns'
        # switches, the zoom and the layout pin on the right.
        bar = Gtk.Box(spacing=8)
        # What is selected and the columns' switches scroll sideways in a narrow window (Maprisma's
        # map_editor: the chips in a horizontal scroll view, the zoom fixed at the right), so the row never
        # makes the page wider than the window and every control stays reachable.
        lead = Gtk.Box(spacing=5, hexpand=True)
        lead_scroll = Gtk.ScrolledWindow(hexpand=True, propagate_natural_width=True, propagate_natural_height=True)
        lead_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        # The row at its natural width: what is selected and the narrow-window note scroll, never "…".
        viewport = Gtk.Viewport(hscroll_policy=Gtk.ScrollablePolicy.NATURAL, scroll_to_focus=True)   # Tab
        viewport.set_child(lead)
        lead_scroll.set_child(viewport)
        self.map_bar_scroller = lead_scroll
        bar.append(lead_scroll)
        self.side_filter = Gtk.Label(xalign=0, hexpand=True)
        self.side_filter.add_css_class("am-agent-detail")
        self.side_filter.set_ellipsize(Pango.EllipsizeMode.END)   # a very long selection in a wide window
        lead.append(self.discover_button())
        lead.append(self.side_filter)
        self.map_show_all = Gtk.Button(label=_("Clear selection"))
        self.map_show_all.add_css_class("flat")
        self.map_show_all.add_css_class("am-small-btn")
        self.map_show_all.set_tooltip_text(_("Clear the selection (Esc)"))
        self.map_show_all.connect("clicked", lambda *_: self.set_selection([]))
        lead.append(self.map_show_all)
        lead.append(self.build_layer_toggles())
        # Zoom: − 100 % + (also Ctrl+scroll on the map, Ctrl+plus / minus / 0).
        zoom = Gtk.Box(spacing=0)
        zoom.add_css_class("am-zoom")
        for text, tip, step in (("−", _("Zoom out (Ctrl+minus, Ctrl+scroll)"), -1),
                                ("100 %", _("Fit columns to width (Ctrl+0)"), 0),
                                ("+", _("Zoom in (Ctrl+plus, Ctrl+scroll)"), 1)):
            button = Gtk.Button(label=text)            # text, not icons: grey like the rest of the control
            button.add_css_class("flat")
            button.add_css_class("am-small-btn")
            button.add_css_class("am-quiet-btn")      # an option, not a must: grey, regular weight
            button.set_tooltip_text(tip)
            button.connect("clicked", lambda _b, d=step: self.zoom_map(d))
            zoom.append(button)
            if step == 0:
                self.zoom_label = button
        bar.append(zoom)
        self.map_3d_btn = Gtk.ToggleButton(label="3D", valign=Gtk.Align.CENTER)
        for css in ("flat", "am-small-btn", "am-quiet-btn"):
            self.map_3d_btn.add_css_class(css)
        self.map_3d_btn.set_active(bool(map_3d.enabled(ai_core.setting("flutter_map_layout"))))
        self.map_3d_btn.set_tooltip_text(_("Switch between 2D flat map and 3D extruded map"))
        self.map_3d_btn.connect("toggled", self._on_map_3d_toggled)
        bar.append(self.map_3d_btn)
        # Right of the zoom: the pin that keeps the map's layout (card places, box order, folded
        # cards) after Refresh and a restart; unpinned, both start from the default layout.
        self.layout_pin = Gtk.Button(valign=Gtk.Align.CENTER)
        for css in ("flat", "am-small-btn", "am-quiet-btn"):
            self.layout_pin.add_css_class(css)
        self.layout_pin.connect("clicked", lambda *_: self.toggle_layout_pin())
        bar.append(self.layout_pin)
        reset = Gtk.Button(icon_name="view-restore-symbolic", valign=Gtk.Align.CENTER)
        for css in ("flat", "am-small-btn", "am-quiet-btn"):
            reset.add_css_class(css)
        reset.set_tooltip_text(_("Default layout") + " — " +
                               _("Put the cards back in their columns and the boxes in the map's own order"))
        reset.connect("clicked", lambda _b: self.side_map.default_layout())
        bar.append(reset)
        self.map_layout_reset = reset
        side.append(bar)
        side.append(self.build_first_card())
        self.side_map = MapView()
        self.side_map.set_layers(ai_core.map_layers())
        self.side_map.set_animate(ai_core.map_animations())
        self.sync_activity_pause()
        self.side_map.set_usage_box({}, ai_core.setting("usage_box_items"), ai_core.setting("usage_box_size"))
        self.map_view = self.side_map      # the one map (code below still says map_view in places)
        self.side_map.on_zoom = lambda _z: self.zoom_changed()
        self.update_layer_toggles()
        self.side_map.on_selection = self.on_map_selection
        self.side_map.move_target_ok = self.move_target_ok
        self.side_map.on_move = lambda node_id, folder, rect: self.confirm_move(self.side_map, rect, node_id, folder)
        self.side_map.pin_tips = (_("Pin: keep its connections lit while the pointer moves over other boxes"),
                                  _("Unpin"))
        self.side_map.on_link = self.on_map_link
        self.side_map.on_traffic = lambda node_id: self.open_traffic(node_id.partition(":")[2])
        self.side_map.traffic_tip = self.traffic_tip
        self.side_map.on_subagents = lambda node_id: self.open_subagents(node_id.partition(":")[2])
        self.side_map.subagents_tip = self.subagents_tip
        self.side_map.agent_link_tip = self.agent_link_tip
        self.side_map.on_relink = self.on_map_relink
        self.side_map.on_pick_model = self.on_map_pick_model
        self.side_map.on_remodel = self.on_map_remodel
        self.side_map.on_attach = self.on_map_attach
        self.side_map.offer_tip = _("{0} can also use {1}'s models: not a connection, nothing to remove. "
                                    "Click one of the models, or draw a line to it, to switch {0} to it.")
        self.side_map.edge_tips = (
            _("Drag its orange hook to another local LLM, or onto empty space to remove it (click the line or "
              "its box to show the hook)"),
            _("Used by {0}. Drag its orange hook onto another model (they switch to it) or onto empty space (they "
              "are disconnected); click the line or its box to show the hook"),
            _("Used by {0}, in use right now: it can be moved or disconnected once it is free (no agent that uses "
              "it running)"),
            _("Loaded, no agent uses it. Drag its orange hook into empty space to unload it, or onto another model "
              "to load that one instead (click the line or its box to show the hook)"),
            _("Used by {0}. Drag its orange hook onto another model: they switch to it (click the line or its box "
              "to show the hook)"),
            _("Drag its orange hook into empty space to sign out (click the line or its box to show the hook)"),
            _("Not working: click the line to see why, then repair or remove it"))
        self.side_map.pick_tip = _("Click: {0} uses this model")
        self.side_map.on_failed_edge = self.show_link_hints
        self.side_map.on_context = lambda node_id, rect, v=self.side_map: self.show_context(v, node_id, rect)
        self.side_map.start_state = self.map_start_state
        self.side_map.on_start = self.map_start
        self.side_map.on_console = self.map_console
        self.side_map.outside_count = lambda node_id: (len(getattr(self, "agent_outside", {}).get(node_id.partition(":")[2]) or ())
                                                       if node_id.startswith("agent:") else 0)
        self.side_map.on_halt = self.map_halt
        self.side_map.halt_tip = _("Stop one of its instances outside this window (terminal windows, background)…")
        self.side_map.on_stop = lambda node_id: (self.ask_stop_runtime(node_id.partition(":")[2])
                                                 if node_id.startswith("runtime:") else
                                                 self.confirm_stop_agent(node_id.partition(":")[2]))
        self.side_map.start_tips = (_("Start here"), _("Show terminal"), _("Stop"),
                                    _("Stop it or only free the GPU memory…"))
        canvas = self.side_map.with_flow_layer()
        self.side_map.header_controls = map_columns.Headers(self, canvas)
        self.side_map.on_sorted_drag = lambda: self.toast(_("Switch to manual order to rearrange."), 4)
        map_scroller = self.page_scroller(canvas, bar_room=False)   # the lights on running agents' paths on top
        map_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)   # zoomed in: sideways too
        side.append(map_scroller)
        self.map_scroller = map_scroller       # Show on map / Fix on map scroll the box into view
        # "Used in N projects" on agent boxes (task 091) and a local LLM's speed symbol: its Setup (093).
        self.side_map.used_tip = main_tabs.used_in_text
        self.side_map.on_used_in = self.projects_for_agent
        self.side_map.setup_tip = _("Setup")
        self.side_map.can_setup = self.can_setup_runtime
        self.side_map.on_setup = lambda node_id: self.setup_runtime(node_id.partition(":")[2])
        self.side_map.set_zoom(ai_core.setting("map_zoom")
                               if isinstance(ai_core.setting("map_zoom"), (int, float)) else 1.0)
        self.side_map.fit_pending = ai_core.setting("map_zoom") == 1.0
        self.load_map_layout()
        self.show_layout_pin()
        self.side_map.on_layout = self.save_map_layout
        self.side_map.card_tip = _("Click to fold or open this card. Drag to move it. Drag a box inside its card to change the order")
        # Each column's summary card (Maprisma's MapGroupCard) and its Expand.
        self.side_map.column_titles = {0: _("MCP servers and skills"), 1: _("Agents"), 2: _("Providers"),
                                       3: _("Models")}
        self.side_map.summary_texts = (_("{0} on · {1} more available"), _("{0} found on this PC · Expand"),
                                       _("None yet · Expand to add one"), _("Expand"))
        self.side_map.summary_counts = self.column_counts
        self.side_map.on_expand = self.open_column
        self.side_map.on_status = self.open_column_status
        self.side_map.on_add = self.map_add
        self.side_map.on_missing = self.missing_menu
        self.side_map.missing_text = _("Not installed")
        self.side_map.add_texts = {"mcp": (_("Add MCP server"), _("Recommended, registry, this PC")),
                                   "skills": (_("Add skills"), _("This PC or the web")),
                                   "model": (_("Add model"), _("Download for {0}"))}
        self.side_map.has_details = lambda node_id: self.details_opener(node_id) is not None
        self.side_map.on_details = lambda node_id: (self.details_opener(node_id) or (lambda: None))()
        self.zoom_label.set_label(f"{round(self.side_map.zoom * 100)} %")
        # The right of the Overview: the map, or a page opened from a card or from the map.
        # Maprisma's overlay window (overlay_window.dart): the map stays in view, dimmed; a page opened from
        # it (a terminal, a review, details) shows in a centred window over it, 80 % wide and 85 % high.
        right = Gtk.Stack(hexpand=True, vexpand=True)
        right.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        right.set_transition_duration(120)
        right.add_named(Gtk.Box(), "map")          # "map": no page over the map
        self.right_stack = right
        self.side_pane = right
        layers = Gtk.Overlay(hexpand=True, vexpand=True)
        layers.set_child(side)
        self.overlay_scrim = Gtk.Box(visible=False, hexpand=True, vexpand=True)
        self.overlay_scrim.add_css_class("am-scrim")
        click = Gtk.GestureClick()
        click.connect("released", lambda *_: self.overlay_scrim_clicked())
        self.overlay_scrim.add_controller(click)
        layers.add_overlay(self.overlay_scrim)
        self.overlay_frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, visible=False)
        self.overlay_frame.add_css_class("am-overlay-window")
        self.overlay_frame.append(right)
        layers.add_overlay(self.overlay_frame)
        layers.connect("get-child-position", self.overlay_position)
        right.connect("notify::visible-child-name", lambda *_: self.update_overlay())
        # The terminal tabs over the map and over the terminals (not over other pages).
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        column.append(self.build_terminal_tabs())
        column.append(layers)
        column.set_visible(False)
        self.right_column = column
        right.connect("notify::visible-child-name", lambda *_: self.update_terminal_tabs())
        body.append(column)
        page.append(body)
        return page

    def can_setup_runtime(self, node_id: str) -> bool:
        """A local LLM with Configure for this PC (installed, its engine has a configuration)."""
        rt = next((r for r in self.inventory.runtimes if f"runtime:{r.key}" == node_id), None)
        return rt is not None and rt.installed and bool(llm_engine.of(rt).config)

    def setup_runtime(self, key: str):
        rt = next((r for r in self.inventory.runtimes if r.key == key), None)
        if rt is not None and rt.installed:
            self.open_provider_config(rt)

    SHOT_FOLDER = "AI Agents Map"      # ~/Pictures/AI Agents Map (shot_save: 0700 folder, 0600 files)

    def take_screenshot(self):
        """F12 (Settings › F12 saves a screenshot), as Maprisma's and the other plugins': this window as it
        is, saved privately by shot_save, then a note to it (optional, saved beside it as .txt)."""
        import shot_save
        window = self.window
        width, height = window.get_width(), window.get_height()
        try:
            snapshot = Gtk.Snapshot()
            Gtk.WidgetPaintable.new(window).snapshot(snapshot, width, height)
            node = snapshot.to_node()
            if node is None:
                raise shot_save.ShotError(_("The screenshot did not work."))
            bounds = Graphene.Rect().init(0, 0, width, height)
            texture = window.get_renderer().render_texture(node, bounds)
            import identity
            folder = shot_save.prepare(identity.short_name())["dir"]
            temporary = os.path.join(folder, f"shot-{os.getpid()}-{int(time.time() * 1000)}.png")
            if not texture.save_to_png(temporary):
                raise shot_save.ShotError(_("The screenshot did not work."))
            saved = shot_save.save(temporary, self.SHOT_FOLDER)
        except (shot_save.ShotError, OSError, GLib.Error) as error:
            self.toast(_("The screenshot could not be saved: {0}").format(error), 8)
            return
        self.screenshot_note(saved)

    def screenshot_note(self, saved: dict):
        """Maprisma's dialog after F12: where the picture is, and what is wrong (optional): Done saves it."""
        import shot_save
        dialog = Gtk.Window(title=_("Save a screenshot"), transient_for=self.window, modal=True, default_width=520)
        dialog.add_css_class("am-card")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_start=18, margin_end=18,
                      margin_top=14, margin_bottom=14)
        where = Gtk.Label(label=_("Screenshot saved: {0}").format(saved.get("shown") or saved.get("path")),
                          xalign=0, wrap=True, selectable=True)
        box.append(where)
        heading = Gtk.Label(label=_("What is wrong? (optional)"), xalign=0)
        heading.add_css_class("am-hint")
        box.append(heading)
        text = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False)
        text.set_size_request(-1, 110)
        frame = Gtk.Frame(child=text)
        box.append(frame)
        done = Gtk.Button(label=_("Done"), halign=Gtk.Align.END)
        done.add_css_class("am-small-btn")

        def finish(*_args):
            buffer = text.get_buffer()
            note = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)
            dialog.close()
            if note.strip():
                try:
                    shot_save.note(saved["path"], self.SHOT_FOLDER, note)
                except (shot_save.ShotError, OSError) as error:
                    self.toast(_("The note could not be saved: {0}").format(error), 8)
        done.connect("clicked", finish)
        box.append(done)
        dialog.set_child(box)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda _c, key, _code, _state: (finish(), True)[1]
                     if key == Gdk.KEY_Escape else False)
        dialog.add_controller(keys)
        self.guard_text_fields_in(box)          # paste only through the bounded read
        dialog.present()
        text.grab_focus()

    OVERLAY_SIZE = (0.8, 0.85)      # Maprisma's overlay window: of the map's width and height

    COLUMNS = {"mcp": 0, "agents": 1, "providers": 2, "models": 3}     # health.Finding.column -> map column

    def update_column_status(self, report):
        """Each map column's state from the health check (Maprisma: the symbol at each column's left):
        red when something there needs fixing, yellow for tips, green when all is fine."""
        status = {}
        for area in getattr(report, "areas", []):
            for finding in area.findings:
                column = self.COLUMNS.get(finding.column)
                if column is None:
                    continue
                rank = {"warn": 2, "hint": 1}.get(finding.level, 0)
                if rank >= {"warn": 2, "hint": 1, "ok": 0}.get(status.get(column, "ok"), 0):
                    status[column] = {2: "warn", 1: "hint"}.get(rank, "ok")
        for column in range(4):
            status.setdefault(column, "ok")
        self.side_map.column_status = status
        self.side_map.queue_draw()

    def open_column_status(self, column: int):
        """A column's state symbol: the list of problems and tips (all columns; that column's first)."""
        self.health_column = next((k for k, v in self.COLUMNS.items() if v == column), None)
        self.open_health()

    def overlay_position(self, layers, widget, allocation):
        """The overlay window's place: centred over the map, 80 % × 85 % (the scrim fills the map)."""
        if widget is not getattr(self, "overlay_frame", None):
            return False
        width, height = layers.get_width(), layers.get_height()
        allocation.width, allocation.height = int(width * self.OVERLAY_SIZE[0]), int(height * self.OVERLAY_SIZE[1])
        allocation.x, allocation.y = (width - allocation.width) // 2, (height - allocation.height) // 2
        return True

    def update_overlay(self):
        """A page over the map: the scrim and the window show; back on the map: both go."""
        shown = (self.right_stack.get_visible_child_name() or "map") != "map"
        self.overlay_scrim.set_visible(shown)
        self.overlay_frame.set_visible(shown)

    def overlay_scrim_clicked(self):
        """A click on the dimmed map beside the window: back, as Esc (the page's own Back)."""
        back = self.back_actions().get(self.page_name())
        back() if back is not None else self.show_page("main")

    def page_name(self) -> str:
        """The page in view: "main" (cards + map), "settings", or a page right of the cards."""
        outer = self.stack.get_visible_child_name()
        if outer != "main":
            return outer
        inner = self.right_stack.get_visible_child_name() or ""
        if inner.startswith("term:"):
            return "terminal"
        return inner if inner in RIGHT_PAGES else "main"

    def show_page(self, name: str):
        if name != "firstagent" and self.page_name() == "firstagent":
            guide_navigation.abandon_read(self)
        if name == "connect":
            self.connect_tidy()
        if name in RIGHT_PAGES:
            self.stack.set_visible_child_name("main")
            self.right_stack.set_visible_child_name(name)
        else:
            if name == "main":
                self.right_stack.set_visible_child_name("map")
            self.stack.set_visible_child_name(name)
        self.place_panes()
        self.update_header()
        self.auto_layers()
        if getattr(self, "jobs_box", None) is not None:
            self.render_jobs()
        # Fields a page filled in after the window was built: paste only through the bounded read.
        page = (self.right_stack if name in RIGHT_PAGES else self.stack).get_visible_child()
        if page is not None:
            self.guard_text_fields_in(page)

    def place_panes(self):
        """The map, or the page opened in its place, takes the whole width."""
        if getattr(self, "right_stack", None) is None:
            return
        # No list beside the map any more: the map (or a page in its place) takes the whole width.
        self.right_column.set_visible(True)

    # --- the terminals started here, as tabs above the map ---------------------------------------

    def build_terminal_tabs(self) -> Gtk.Widget:
        """Above the map and the terminals, only while an agent has a terminal here: a legend
        (as in App Manager) over one tab per terminal with a dot: working, running or ended.
        A click shows it; the terminal in view has its tab marked."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP_TIGHT)
        box.set_margin_bottom(ai_core.GAP)
        top = Gtk.Box(spacing=10)
        heading = Gtk.Label(label=_("Terminals").upper(), xalign=0, hexpand=True)
        heading.add_css_class("am-section-title")
        top.append(heading)
        for state, text in (("working", _("working")), ("running", _("running")), ("ended", _("ended"))):
            item = Gtk.Label(label="● " + text)
            item.add_css_class("am-tab-legend")
            item.add_css_class(f"am-tab-{state}")
            top.append(item)
        box.append(top)
        self.terminal_tab_row = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=False,
                                            column_spacing=6, row_spacing=6, max_children_per_line=50)
        box.append(self.terminal_tab_row)
        box.set_visible(False)
        self.terminal_tabs = box
        self.working_agents = set()
        return box

    def update_terminal_tabs(self):
        if getattr(self, "right_stack", None) is None:
            return
        row = self.terminal_tab_row
        shown = self.right_stack.get_visible_child_name() or ""
        while (child := row.get_first_child()) is not None:
            row.remove(child)
        for command, pane in self.sessions.items():
            state = ("working" if command in self.working_agents else "running") if pane.running else "ended"
            tab = Gtk.Box(spacing=0)
            tab.add_css_class("am-term-tab")
            if shown == f"term:{command}":
                tab.add_css_class("am-term-tab-current")
            button = Gtk.Button()
            button.add_css_class("flat")
            content = Gtk.Box(spacing=6)
            dot = Gtk.Label(label="●")
            dot.add_css_class("am-tab-dot")
            dot.add_css_class(f"am-tab-{state}")
            content.append(dot)
            content.append(Gtk.Label(label=pane.agent.name))
            button.set_child(content)
            button.set_tooltip_text(pane.state_label.get_label())
            button.connect("clicked", lambda _b, c=command: self.show_terminal(c))
            tab.append(button)
            if not pane.running:
                close = Gtk.Button(icon_name="window-close-symbolic")
                close.add_css_class("flat")
                close.set_tooltip_text(_("Close this terminal"))
                close.connect("clicked", lambda _b, c=command: self.close_terminal(c))
                tab.append(close)
            row.append(tab)
        self.terminal_tabs.set_visible(bool(self.sessions) and (shown == "map" or shown.startswith("term:"))
                                       and ai_core.setting("terminal_tabs") is not False)

    def close_terminal(self, command: str):
        """An ended agent's terminal: its tab and the terminal go away."""
        pane = self.sessions.get(command)
        if pane is None or pane.running:
            return
        if self.right_stack.get_visible_child() is pane:
            back = getattr(pane, "back", None)       # an install: where it was started from
            back() if back is not None else self.show_view("main", save=False)
        del self.sessions[command]
        self.right_stack.remove(pane)
        self.update_terminal_tabs()
        self.refresh_overview()

    # --- GPU memory and activity (as LLM Monitor shows them) --------------------------------------

    def build_gpu_line(self) -> Gtk.Widget:
        """Above the map, as in LLM Monitor: GPU MEMORY (in use, free, a bar split into
        local LLMs / desktop & apps / free, with a legend) and GPU ACTIVITY (load,
        temperature, power, a bar; green while a model is generating)."""
        colors = lambda name, alpha=1.0: self.side_map.color(name, alpha)
        line = Gtk.Box(spacing=24, homogeneous=True)
        line.set_margin_bottom(0)

        def block(title):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP_TIGHT, hexpand=True)
            heading = Gtk.Label(label=title.upper(), xalign=0)
            heading.add_css_class("am-section-title")
            box.append(heading)
            top = Gtk.Box(spacing=8)
            main = Gtk.Label(xalign=0, hexpand=True)
            main.add_css_class("am-agent-name")
            side = Gtk.Label(xalign=1)
            side.add_css_class("am-agent-detail")
            top.append(main)
            top.append(side)
            box.append(top)
            meter = Meter(colors, 100, 10)
            meter.set_hexpand(True)
            box.append(meter)
            line.append(box)
            return box, main, side, meter

        memory, self.gpu_memory_text, self.gpu_free_text, self.gpu_memory = block(_("GPU memory"))
        legend = Gtk.Box(spacing=16)
        legend.set_margin_top(4)
        self.gpu_legend = {}
        for key, name, alpha, outlined in (("llm", _("Local LLMs"), 1.0, False), ("other", _("Desktop & apps"), 0.45, False),
                                           ("free", _("Free"), 1.0, True)):
            item = Gtk.Box(spacing=6)
            swatch = Gtk.DrawingArea(content_width=10, content_height=10, valign=Gtk.Align.CENTER)
            swatch.set_draw_func(lambda _a, cr, w, h, k=key, a=alpha, o=outlined: self.draw_swatch(cr, w, h, k, a, o))
            label = Gtk.Label(xalign=0)
            label.add_css_class("am-agent-detail")
            item.append(swatch)
            item.append(label)
            legend.append(item)
            self.gpu_legend[key] = (name, label)
        memory.append(legend)
        _activity, self.gpu_activity_text, self.gpu_activity_side, self.gpu_activity = block(_("GPU activity"))
        line.set_visible(False)        # until the first reading (no GPU: never)
        self.gpu_line = line
        self.gpu_timer = None
        self.gpu_reading = False
        self.running = {}        # agent command -> the model of each open instance ("" = its settings')
        return line

    def draw_swatch(self, cr, width, height, key, alpha, outlined):
        MapView.rounded(cr, 0, 0, width, height, 2)
        if outlined:
            cr.set_source_rgba(*self.side_map.color("dim"))
            cr.set_line_width(1)
            cr.stroke()
        else:
            cr.set_source_rgba(*self.side_map.color("accent" if key == "llm" else "fg", alpha))
            cr.fill()

    def start_gpu_poll(self):
        self.stop_gpu_poll()
        self.poll_gpu()
        self.gpu_timer = GLib.timeout_add_seconds(2, self.poll_gpu)

    def stop_gpu_poll(self):
        if self.gpu_timer:
            GLib.source_remove(self.gpu_timer)
            self.gpu_timer = None

    def poll_gpu(self):
        if self.gpu_reading:
            return True
        self.gpu_reading = True
        runtimes = list(self.inventory.runtimes)
        commands = self.installed_commands()
        keep = (ai_core.setting("subagents_minutes"), ai_core.setting("subagents_kept"))   # Settings › Subagents
        # On the Projects tab only what does not belong to the map: which agents run and work (the
        # terminals, closing) and the opt-in activity log; GPU, usage box, subagents and the rest wait.
        light = getattr(self, "main_tab", "map") == "projects" or not getattr(self, "tab_decided", True)
        light = light or getattr(self.side_map, "activity_paused", False)
        seed = light and not getattr(self, "limits_seeded", True)
        logging = ai_core.setting("ai_activity_log") is True

        def work():
            try:
                if light:
                    light_work()
                    return
                try:
                    usage = gpu_usage.snapshot(runtimes)
                except Exception:
                    usage = None
                try:
                    stamp = (inventory.models_stamp(runtimes), agents.install_stamp(), agent_details.setup_stamp(commands))
                except Exception:
                    stamp = None
                pids = {}
                running = self.running_now(pids)
                agent_outside = self.outside_instances(pids)   # instances outside this window: the map's console
                try:
                    working = self.working_now(pids, usage, runtimes)
                except Exception:
                    working = set(running)
                try:
                    self.observe_activity(working, pids, usage, runtimes)   # the AI activity log (opt-in)
                except Exception:
                    pass
                try:
                    outside = self.outside_now(usage, runtimes)
                except Exception:
                    outside = {}
                try:
                    mcp_busy = self.mcp_now(pids, working)
                except Exception:
                    mcp_busy = set()
                try:
                    readings = self.usage_box_now(working, runtimes)
                except Exception:
                    readings = {}
                try:
                    helpers = {command: subagents.of(command, pids.get(command, ()), recent=keep[0] * 60, kept=keep[1])
                               for command in running if subagents.where(command)}
                except Exception:
                    helpers = {}
                try:
                    using = subagents.agents_using_agents(pids)
                except Exception:
                    using = set()
                # An agent's usage record written again (the desktop's updater, a sign-in, a changed plan):
                # its plan, limits and battery read again (only the agents whose record changed).
                try:
                    records = agent_details.usage_stamps()
                    known_records = getattr(self, "usage_stamps", None)
                    renewed = {c: agent_details.details_for(c)          # also a record that went: its battery goes
                               for c in agent_details.renewed_records(known_records, records, commands)}
                except Exception:
                    records, renewed = None, {}
                GLib.idle_add(done, usage, running, working, outside, stamp, mcp_busy, readings, helpers, using,
                              records, renewed, pids, agent_outside)
            except Exception:
                GLib.idle_add(_clear_reading)

        def _clear_reading():
            self.gpu_reading = False
            return False

        def light_work():
            usage = None
            if logging:
                try:
                    usage = gpu_usage.snapshot(runtimes)
                except Exception:
                    usage = None
            pids = {}
            running = self.running_now(pids)
            try:
                working = self.working_now(pids, usage, runtimes)
            except Exception:
                working = set(running)
            try:
                self.observe_activity(working, pids, usage, runtimes)   # the AI activity log (opt-in)
            except Exception:
                pass
            # Kept on Projects too: an agent's usage record written again (plan, limits) for the red-limit
            # and daily-cost notifications (small files, only the agents whose record changed).
            try:
                records = agent_details.usage_stamps()
                if seed:
                    # A start on Projects: every agent's plan and limits once, off the GTK thread and
                    # without drawing the map, so red limits and daily costs are watched from the start.
                    renewed = {c: agent_details.details_for(c) for c in commands}
                else:
                    renewed = {c: agent_details.details_for(c) for c in
                               agent_details.renewed_records(getattr(self, "usage_stamps", None), records, commands)}
            except Exception:
                records, renewed = None, {}
            GLib.idle_add(light_done, running, working, records, renewed, seed, pids)

        def light_done(running, working, records=None, renewed=None, seeded=False, pids=None):
            self.gpu_reading = False
            if pids is not None:
                self.agent_pids = pids
            if seeded and records is not None:
                self.limits_seeded = True
            self.limits_maintenance(records, renewed)
            if working != self.working_agents:
                self.working_agents = set(working)
                self.update_terminal_tabs()
            if running != self.running:
                self.running = running
                self.map_stale = True          # drawn again when the AI Map shows
            self._write_bar_status(len(self.working_agents))
            return False

        def done(usage, running, working, outside, stamp, mcp_busy, readings, helpers, using, records=None,
                 renewed=None, pids=None, agent_outside=None):
            self.gpu_reading = False
            if pids is not None:
                self.agent_pids = pids
            if agent_outside is not None:
                self.agent_outside = agent_outside
            self.limits_maintenance(records, renewed)
            self.set_subagent_lists(helpers)
            self.side_map.set_agent_links({(f"agent:{user}", f"agent:{used}") for user, used in using})
            self.side_map.set_working(working)
            self._write_bar_status(len(working))
            self.side_map.set_usage_box({f"agent:{command}": r for command, r in readings.items()})
            self.side_map.set_mcp_busy(mcp_busy)
            self.side_map.set_outside({rid: {mid: _("in use · {0}").format(names) for mid, names in models.items()}
                                       for rid, models in outside.items()})
            if working != self.working_agents:
                self.working_agents = set(working)
                self.update_terminal_tabs()
            if usage is not None and self.window.is_visible():
                self.show_gpu(usage, runtimes)
            # A model or an agent came or went (also outside the app: Omarchy's menu, mise, pacman), an
            # agent's model or providers were changed in its own settings, or LM Studio rewrote its model
            # index: read them again, and check the setup for the header's "!".
            known = getattr(self, "models_stamp", None)
            if stamp is not None and known is not None and stamp != known and same_objects(runtimes, self.inventory.runtimes) \
                    and self.window.is_visible() and self.side_map.link is None and self.page_name() == "main":
                self.collect()
                self.refresh_overview()
                self.refresh_map()
                self.run_health()
            if running != self.running and self.window.is_visible():
                # An agent was opened or closed: its dot, its model and its card change; a local LLM
                # none of whose agents runs now may give its GPU memory back (asked in a toast).
                self.offer_gpu_cleanup(self.running, running, usage)
                self.running = running
                self.refresh_overview()
                self.refresh_map()
            return False

        threading.Thread(target=work, daemon=True).start()
        return True

    def limits_maintenance(self, records, renewed):
        """Every poll, on either tab: renewed usage records become the agents' batteries, limits past
        their reset are cleared, and today's costs are checked (the red and daily-cost notifications)."""
        if records is not None:
            self.usage_stamps = records
        if renewed:
            infos = getattr(self, "agent_infos", None)
            if not isinstance(infos, dict):
                infos = self.agent_infos = {}        # kept, also before the map was ever drawn
            for command, info in renewed.items():
                infos[command] = info
                self.set_agent_battery(command, info.limits, show=False)
            self.show_batteries()
            self.update_costs(force=True)
        self.batteries_past_reset()
        self.update_costs()

    def refresh_gpu_software(self):
        """The GPU card's software line, looked at on a thread (llama.cpp's devices take a few
        seconds); again after an install of one of them (watch_install)."""
        import gpu_stack
        self.gpu_software_done = True

        def work():
            try:
                gpu = install_ctl.detect_gpu()
                # A local LLM that runs on ROCm counts it as there, wherever that ROCm lives.
                on_rocm = any(llm_engine.of(r).build_now(r) == "rocm" for r in self.inventory.runtimes
                              if r.installed and llm_engine.of(r).builds)
                stack = gpu_stack.look(gpu.vendor, rocm_in_use=on_rocm)
            except Exception:
                stack = None
            GLib.idle_add(done, stack)

        def done(stack):
            box = self.gpu_software
            self.clear_box(box)
            if stack is None:
                return False
            parts = stack.summary() + [_("PyTorch {0} ({1})").format(t.version, t.backend) for t in stack.torches[:3]]
            line = Gtk.Label(label=_("Software: {0}").format(" · ".join(parts) if parts else _("none found")),
                             xalign=0, wrap=True, max_width_chars=1)
            line.add_css_class("am-agent-detail")
            box.append(line)
            wanted = gpu_stack.wanted(stack)
            if wanted:
                row = Gtk.Box(spacing=ai_core.GAP_INLINE)
                hint = Gtk.Label(label=_("Optional:"), xalign=0)
                hint.add_css_class("am-agent-detail")
                row.append(hint)
                for key in wanted:
                    row.append(self.action_button(_("Install {0}…").format(gpu_stack.PACKAGES[key][0]),
                                                  on_click=lambda k=key: self.offer_install("tool", k)))
                box.append(row)
            return False
        threading.Thread(target=work, daemon=True).start()

    def show_gpu(self, usage, runtimes):
        gib = gpu_usage.gib
        total = usage.vram_total
        self.guide_vram = total
        self.gpu_card.group_card.set_visible(False)     # Maprisma has no GPU card over the map
        if total:
            free = max(0, total - usage.vram_used)
            self.gpu_memory.set_parts([(usage.llm_vram / total, "accent", 1.0), (usage.other_vram / total, "fg", 0.45)])
            self.gpu_memory_text.set_label(_("{0} of {1} GB in use").format(gib(usage.vram_used), gib(total)))
            self.gpu_free_text.set_label(_("{0} GB free").format(gib(free)))
            for key, size in (("llm", usage.llm_vram), ("other", usage.other_vram), ("free", free)):
                name, label = self.gpu_legend[key]
                label.set_label(f"{name}  {gib(size)} GB")
        busy = usage.busy or 0
        self.gpu_activity.set_parts([(busy / 100, "green" if usage.generating else "accent", 1.0)])
        self.gpu_activity_text.set_label(f"{round(busy)} %" + ("  ·  " + _("generating") if usage.generating else ""))
        summary = "  ·  ".join(x for x in (self.gpu_memory_text.get_label() if total else "",
                                           self.gpu_activity_text.get_label()) if x)
        self.gpu_card.group_summary.set_label(summary)
        extra = [f"{round(usage.temp)} °C" if usage.temp else "", f"{round(usage.power)} W" if usage.power else ""]
        self.gpu_activity_side.set_label("  ·  ".join(e for e in extra if e))
        self.side_map.set_usage(usage)
        # Running local LLMs: the GPU memory still free, a memory chip in a battery's colours (on the
        # map's box and on Setup's card).
        free = max(0, usage.vram_total - usage.vram_used)
        self.gpu_batteries = {f"runtime:{key}": level for key, use in usage.runtimes.items() if use.running
                              for level in [agent_details.gpu_battery(free, usage.vram_total, use.vram)] if level}
        self.show_batteries()
        # The watcher (or something else) started or stopped a local LLM: show it.
        changed = any(rt.running != usage.runtimes[rt.key].running
                      or (rt.running and rt.server_off == usage.runtimes[rt.key].serving)
                      for rt in runtimes if rt.key in usage.runtimes)
        if changed and same_objects(runtimes, self.inventory.runtimes) and self.side_map.link is None \
                and self.page_name() == "main":
            self.collect()
            self.refresh_overview()
            self.refresh_map()

    def collect(self):
        """Everything both views show (file system and /proc only, ~0.1 s)."""
        self.map_generation = getattr(self, "map_generation", 0) + 1   # a background read is older now
        self.agent_list = agents.list_agents()
        self.inventory = inventory.collect(self.agent_list)
        try:
            self.models_stamp = (inventory.models_stamp(self.inventory.runtimes), agents.install_stamp(),
                                 agent_details.setup_stamp(self.installed_commands()))
        except Exception:
            self.models_stamp = None
        self.configured_now = None     # installed_mcp() reads the settings again
        self.agent_pids = {}
        self.running = self.running_now(self.agent_pids)
        self.agent_outside = self.outside_instances(self.agent_pids)
        try:
            changed = provider_watch.write_config(self.inventory)
        except OSError:
            changed = False
        if changed:
            self.sync_provider_watch()

    def working_now(self, pids: dict, usage, runtimes) -> set:
        """The running agents that work right now (agent_activity): the map's lines flow for them."""
        if not hasattr(self, "activity"):
            self.activity = agent_activity.Activity()
        states = {}
        if any(herdr_state.server_running(sock) for _name, sock in herdr_state.sessions()):
            for pane in herdr_state.snapshot() or []:
                states.setdefault(pane.agent, set()).add(pane.state)
        generating = set()
        if usage is not None and usage.generating:
            for rt in runtimes:
                use = usage.runtimes.get(rt.key)
                if use is not None and use.running:
                    generating.update(rt.active_agents)
        return self.activity.working(pids, states, generating)

    def usage_box_now(self, working, runtimes) -> dict:
        """{agent: usage_box.Reading} of the working agents, for the usage statistics box on their
        flowing lines; an agent on a local LLM whose files do not say its context size gets the
        one that LLM loads its model with."""
        if self.side_map.animate == "off" or not working or not ai_core.setting("usage_box"):
            return {}
        if not hasattr(self, "usage_readings"):
            self.usage_readings = usage_box.Rates()
        readings = self.usage_readings.readings(working)
        graph = self.side_map.graph
        for command, reading in readings.items():
            if reading.window or graph is None:
                continue
            model = next((e.target for e in graph.edges
                          if e.kind == "default" and e.source == f"agent:{command}"), "")
            if not model.startswith("model:runtime:"):
                continue
            key, _, name = model[len("model:runtime:"):].partition(":")
            rt = next((r for r in runtimes if r.key == key), None)
            real = next((m for m in (rt.models if rt else ()) if isinstance(m, str) and m.lower() == name), "")
            if real:
                reading.window = llm_engine.of(rt).model_context(rt, real)
        return readings

    def mcp_now(self, pids: dict, working) -> set:
        """{(agent, server)}: the MCP servers the working agents call right now (mcp_activity),
        for the light on their lines. Their entries are read again every 30 s."""
        if self.side_map.animate == "off" or not working:
            return set()
        if not hasattr(self, "mcp_activity"):
            self.mcp_activity = mcp_activity.Activity()
            self.mcp_entries = (0.0, {})
        read_at, entries = self.mcp_entries
        if time.monotonic() - read_at > 30:
            entries = {}
            for agent, names in self.inventory.agent_mcp.items():
                raw = mcp_ctl.raw_entries(agent) if names else {}
                entries[agent] = {name: entry for name in names if (entry := mcp_ctl.normal(raw.get(name)))}
            self.mcp_entries = (time.monotonic(), entries)
        working_pids = {agent: pids[agent] for agent in working if pids.get(agent) and entries.get(agent)}
        if not working_pids:
            return set()
        return self.mcp_activity.in_use(working_pids, entries, inventory.own_processes(), inventory.parent_pid)

    def outside_now(self, usage, runtimes) -> dict:
        """Who uses the running local LLMs (llm_clients, kept for the menu and the details page),
        and {runtime id: {model id: "Video Trans"}} where an app outside the map generates now: its light
        and its name on the map."""
        if not hasattr(self, "llm_clients"):
            self.llm_clients = llm_clients.Clients()
        if usage is None:
            return {}
        ports = {rt.key: gpu_usage.port_of(rt) for rt in runtimes
                 if (use := usage.runtimes.get(rt.key)) is not None and use.running}
        # ~1.5 s of this poll's 2 s: requests and short replies fall between single samples. Connections
        # are only read while the GPU works, unless a local LLM has a model loaded outside the GPU's memory.
        on_cpu = any("loaded" in usage.runtimes[key].models.values() and usage.runtimes[key].vram < gpu_usage.MODEL_VRAM
                     for key in ports)
        peak = self.llm_clients.update(ports, self.agent_names(), samples=15, probe=gpu_usage.busy_now,
                                       busy=None if on_cpu else gpu_usage.BUSY_PERCENT)
        # Generating counts for llm_clients.ACTIVE seconds after it was last seen, like the clients.
        now = time.monotonic()
        if usage.generating or (usage.loaded and (peak or 0) >= gpu_usage.BUSY_PERCENT):
            self.generated_at = now
        recently = now - getattr(self, "generated_at", -1e9) <= llm_clients.ACTIVE
        outside, agents = {}, set(self.agent_names().values())
        for key in ports:
            loaded = [m for m, state in usage.runtimes[key].models.items() if state == "loaded"]
            names = [name for name, age in self.llm_clients.recent(key) if age <= llm_clients.ACTIVE
                     and name not in agents]
            if loaded and names and recently:
                outside[f"runtime:{key}"] = {f"model:runtime:{key}:{m}": ", ".join(names[:3]) for m in loaded}
        return outside

    def runtime_users(self, key: str) -> str:
        """"Video Trans · now, Hermes · 12 s ago": who used this local LLM lately ("" nobody)."""
        clients = getattr(self, "llm_clients", None)
        rows = clients.recent(key) if clients is not None else []
        return ", ".join(f"{name} · " + (_("now") if age <= llm_clients.ACTIVE else
                                        _("{0} s ago").format(round(age))) for name, age in rows[:6])

    def running_now(self, pids: dict | None = None) -> dict:
        """Agent command -> the model each open instance runs with (/proc only); pids gets
        {agent: [process ids]} when given."""
        names = [a.command for a in getattr(self, "agent_list", []) if a.installed]
        try:
            found = provider_watch.agent_instances(names, pids=pids)
        except OSError:
            return {}
        return {name: sorted(provider_watch.instance_model(name, args) for args in found[name]) for name in found}

    def instance_label(self, agent) -> str:
        """"running · opus" for an agent with an open instance, "" otherwise."""
        models = self.running.get(agent.command)
        if not models:
            return ""
        configured = graph.split_model(agent_details.details_for(agent.command).model)[0]
        names = sorted({graph.split_model(m)[0] if m else configured for m in models} - {""})
        pane = getattr(self, "sessions", {}).get(agent.command)
        here = pane is not None and pane.running and pane.pid
        if len(models) == 1:
            state = _("running here") if here else _("running")
        else:
            state = _("{0} running").format(len(models)) + (" · " + _("one here") if here else "")
        return " · ".join([state] + names)

    def sync_provider_watch(self):
        """The watcher that starts an agent's local LLMs with it (and stops them when it
        closes) runs while the setting is on and some agent is connected to a local LLM.
        It is a user service, so it works with this window closed and after a reboot."""
        wanted = bool(ai_core.setting("providers_with_agents")) and \
            any(rt.agents and runtime_ctl.can_control(rt) for rt in self.inventory.runtimes)
        threading.Thread(target=provider_watch.ensure_service, args=(wanted,), daemon=True).start()

    def refresh_overview(self):
        """An empty Asterism's welcome above the map, and the hints (new on this PC, new versions,
        updates) on the problem page, counted by the header's !."""
        while (child := self.hint_area.get_first_child()) is not None:
            self.hint_area.remove(child)
        self.hint_area.set_visible(False)
        if getattr(self, "side_map", None) is not None:
            try:
                self.side_map.set_updates(self.map_update_badges())    # the boxes' ↑ version (task 068)
            except Exception:
                pass                        # a badge never keeps the hints from showing
        self.hint_buttons = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)   # one width for the hints' buttons
        self.map_empty = not harnesses.all_harnesses() and not providers.all_providers() \
            and hasattr(self, "adapter_addons") and bool(self.adapter_addons())
        while (child := self.empty_area.get_first_child()) is not None:
            self.empty_area.remove(child)
        guide = not self.map_empty and self.first_agent_wanted()
        on_guide = getattr(self, "stack", None) is not None and self.page_name() == "firstagent"
        self.empty_area.set_visible((self.map_empty or guide) and not on_guide)
        if guide:
            # Add-ons on, but no agent works yet: the first-agent guide (first_agent_page).
            self.first_agent_card(self.empty_area)
        if self.map_empty:
            # An empty Asterism: nothing switched on yet (above the empty map).
            empty = self.empty_state("application-x-addon-symbolic", _("Nothing on the map yet"),
                                     _("AI Agents Map shows the agents and local LLMs you switch on. Set up switches on "
                                       "the ones found on this PC with one click."))
            row = Gtk.Box(spacing=ai_core.GAP_INLINE, halign=Gtk.Align.CENTER, margin_top=12)
            self.empty_actions_row = row     # one under the other in a narrow window (narrow_map_page)
            # No agent works yet: the first-agent guide is the main way in; Setup and Add-ons beside it.
            first = self.first_agent_wanted()
            choices = ([(_("Set up your first agent"), self.open_first_agent)] if first else []) + \
                [(_("Set up AI Agents Map"), self.open_setup), (_("Add-ons"), self.open_addons)]
            for index, (label, run) in enumerate(choices):
                row.append(self.action_button(label, role="primary" if index == 0 else "secondary", size="page",
                                              on_click=run))
            empty.append(row)
            self.empty_area.append(empty)
            self.narrow_map_page()
        if not getattr(self, "gpu_software_done", False):
            self.refresh_gpu_software()
        self.overview_hints(*self.new_found())
        self.update_problem_button()
        self.update_smart_check_button()            # problems and hints: the header's !
        if getattr(self, "stack", None) is not None and self.page_name() == "setup":
            GLib.idle_add(self.refresh_setup)       # Setup's cards follow too (a removal, an update)

    def overview_hints(self, new_mcp, new_skills):
        """The hint area above the map, one line each."""
        inv = self.inventory
        # The hint area: what was found on this PC, then what else could be set up.
        def listed(names, most):
            return ", ".join(names[:most]) + ("…" if len(names) > most else "")
        if new_mcp or new_skills:
            buttons = ([(_("Add MCP server…"), self.open_add_mcp)] if new_mcp else []) + \
                      ([(_("Add skills…"), self.open_add_skills)] if new_skills else [])
            self.hint_line(_("New on this PC: {0}").format(
                listed([c.name for c in new_mcp] + [s.origin for s in new_skills], 5)), buttons)
        # Agents and local LLMs on this PC that are not on the map: their add-on is off (Setup
        # switches it on) or not installed yet (the Add-ons page gets it). One line each.
        for state, opener, button in (("off", self.open_my_setup, _("Setup")),
                                      ("new", lambda: self.open_addons(), _("Get add-ons"))):
            waiting = [entry.name for entry, s in getattr(self, "addon_suggestions", []) if s == state]
            if waiting:
                self.hint_line(ngettext("{0} is on this PC but not on the map", "{1} are on this PC but not on the map",
                                        len(waiting)).format(listed(waiting, 1), listed(waiting, 3)),
                               [(button, opener)])
        # Newer versions of installed add-ons in the signed catalog (Asterism): say so, one click for all.
        pending = self.addon_update_items() if not getattr(self, "addons_updating", False) else []
        if pending:
            self.hint_line(_("Add-on updates ready: {0}").format(listed([i.name for i in pending], 3)),
                           [(_("Update all"), self.update_all_addons), (_("Add-ons"), lambda: self.open_addons())])
        versions = getattr(self, "new_versions", [])
        if versions:
            self.hint_line(_("New version found: {0} · Add MCP server › Look inside… to use it").format(
                listed(versions, 3)), [(_("Add MCP server…"), self.open_add_mcp)])

        for update in agent_updates.still_open(getattr(self, "updates", []), self.agent_list, inv.runtimes):
            self.hint_line(_("{0} {1} is available (you have {2})").format(update.name, update.available, update.current),
                           [(_("Update"), lambda u=update: self.run_update(u))])
        if install_ctl.llama_unit_migration_plan() is not None:
            self.hint_line(
                _("llama.cpp's service file is missing the model-folder and restart-limit guards"),
                [(_("Review…"), self.open_llama_unit_migration)],
            )
        # The daily AI checks (Settings): MCP servers' updates an agent found on the web.
        for update in self.open_ai_mcp_updates():
            self.hint_line(self.mcp_update_text(update), self.mcp_update_buttons(update), tip=update.notes)


    def open_ai_mcp_updates(self) -> list:
        """The AI checks' updates the agents do not use yet (one moved by the map's Update is gone)."""
        try:
            return mcp_updates.still_open(self.ai_mcp_updates, mcp_updates.installed_servers())
        except (OSError, ValueError):
            return list(self.ai_mcp_updates)

    @staticmethod
    def mcp_update_text(update) -> str:
        if mcp_updates.on_pc(update):
            return _("MCP server {0} {1} is on this PC, the agents still start {2}").format(
                update.name, update.latest, update.current)
        return _("MCP server {0} {1} is available (you have {2})").format(update.name, update.latest, update.current)

    def update_menu_items(self, node_id: str, popover) -> list:
        """A box's update, first in its menu (Maprisma task 068): Update with AI… (an agent checks the
        release and does it in a terminal tab, asking before each step) and Update now (as before)."""
        items = []
        update = self.open_updates().get(node_id)
        if update is not None and update.kind in ("agent", "runtime"):
            taskers = ai_helper.task_agents({a.command for a in self.agent_list if a.installed})
            helper = agent_updates.update_helper(update.key, taskers)
            if helper is not None:
                items.append(self.menu_item(
                    _("Update with AI…"), popover,
                    lambda: self.do_with_agent(f"update:{update.key}", _("Update {0}").format(update.name),
                                               agent_updates.task_prompt(update), agent=helper),
                    _("{0} looks at what changes and does the update in a terminal tab, asking before each "
                      "step").format(ai_helper.name_of(helper))))
        direct = self.item_update(node_id)
        if direct is not None:
            label = _("Update now") if update is not None and update.kind in ("agent", "runtime") else direct[0]
            items.append(self.menu_item(label, popover, direct[1]))
        return items

    def map_update_badges(self) -> dict:
        """{box id: newer version}: the map's ↑ version (agents, local LLMs, MCP servers, add-ons)."""
        badges = {node_id: update.available for node_id, update in self.open_updates().items() if update.available}
        for entry in getattr(self, "addons_entries", None) or []:
            installed = next((a for a in getattr(self, "addons", []) if a.id == entry.id), None)
            if installed is None or installed.state != "loaded" or entry.version == installed.version:
                continue
            for name in installed.provides:
                for node_id in (f"agent:{name}", f"runtime:{name}"):
                    badges.setdefault(node_id, entry.version)
        return badges

    def mcp_update_buttons(self, update) -> list:
        """An AI check's update: downloaded already → the map moves the agents (no second download);
        else its release page and "Do it with …"."""
        if mcp_updates.on_pc(update):
            return [(_("Use it…"), self.check_mcp_updates)]
        buttons = [(_("Release page"), lambda: self.open_uri(update.url))]
        agent = self.task_agent()
        if agent:
            buttons.append((_("Do it with {0}…").format(ai_helper.name_of(agent)),
                            lambda: self.do_with_agent(f"mcp-update:{update.name}", _("Update {0}").format(update.name),
                                                       mcp_updates.task_prompt(update), on_end=self.after_mcp_task,
                                                       agent=agent)))
        return buttons

    def after_mcp_task(self):
        """An update task's terminal ended: what it downloaded shows as "Use it…" at once."""
        self.check_new_apps()
        self.refresh_overview()
        if self.page_name() == "smartcheck":
            self.fill_smart_check()

    def agent_names(self) -> dict:
        names = {a.command: a.name for a in self.agent_list}
        names.update(mcp_ctl.llm_clients())
        return names

    def run_update(self, update):
        """An update from the hint area: ours on the Update page, the others in a terminal of their own
        (the card shows the new version on the next open)."""
        if not self.rule_allows("update", "agents" if update.kind == "agent" else "providers", update.key):
            return
        if update.page:
            import types
            target = next((rt for rt in self.inventory.runtimes if rt.key == update.key), None) \
                or types.SimpleNamespace(key=update.key, name=update.name, installed=True)
            self.open_install(target, "update")
            return
        if not agent_updates.run_in_terminal(update.command):
            self.show_notice(_("No terminal found (xdg-terminal-exec)"))
            return
        self.updates = [u for u in getattr(self, "updates", []) if u is not update]
        agent_updates.forget()
        self.refresh_overview()
        self.show_notice(_("Updating {0} in a terminal: {1}").format(update.name, " ".join(update.command)))

    def hint_line(self, text: str, buttons=(), tip: str = ""):
        """A hint in the area below the cards, with buttons that act on it: every line's
        buttons in one column at the right edge, all of one width (hint_buttons)."""
        line = Gtk.Box(spacing=8)
        if tip:
            line.set_tooltip_text(tip)
        label = Gtk.Label(label=text, xalign=0, wrap=True, max_width_chars=1, hexpand=True)
        label.add_css_class("am-agent-detail")
        line.append(label)
        for title, action in buttons:
            button = Gtk.Button(label=title, valign=Gtk.Align.CENTER)
            button.add_css_class("am-small-btn")
            button.add_css_class("am-quiet-btn")
            button.connect("clicked", lambda *_a, act=action: act())
            self.hint_buttons.add_widget(button)
            line.append(button)
        self.hint_area.append(line)
        self.hint_area.set_visible(True)

    def set_selection(self, ids):
        """The map's selection; one agent at most (the last one picked)."""
        ids = list(dict.fromkeys(ids))
        agents = [i for i in ids if i.startswith("agent:")]
        self.selection = [i for i in ids if not i.startswith("agent:") or i == agents[-1]]
        for view in (self.side_map,):
            view.set_selected(self.selection)
        self.update_selection_labels()

    @staticmethod
    def boxed_list() -> Gtk.ListBox:
        listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        listbox.add_css_class("boxed-list")
        return listbox

    @staticmethod
    def plain_row(title: str, subtitle: str = "") -> Adw.ActionRow:
        """A row whose texts are never markup (they carry paths, names, settings values, errors)."""
        row = Adw.ActionRow(title=title, subtitle=subtitle, use_markup=False)
        row.set_title_lines(0)
        row.set_subtitle_lines(0)
        return row

    def detail_grid(self, box, rows):
        """rows: (label, value, tooltip); empty values are left out. In a box marked am-boxed
        (the details pages) as libadwaita property rows, else as a compact grid."""
        if box.has_css_class("am-boxed"):
            listbox = self.boxed_list()
            for label, value, tip in rows:
                if not value:
                    continue
                row = self.plain_row(label, value)
                row.add_css_class("property")
                row.set_subtitle_selectable(True)
                if tip:
                    row.set_tooltip_text(tip)
                listbox.append(row)
            if listbox.get_first_child() is not None:
                box.append(listbox)
            return
        grid = Gtk.Grid(column_spacing=10, row_spacing=4)
        index = 0
        for label, value, tip in rows:
            if not value:
                continue
            name = Gtk.Label(label=label, xalign=0, yalign=0)
            name.add_css_class("am-line-label")
            name.set_size_request(DETAIL_LABEL_WIDTH, -1)
            text = Gtk.Label(label=value, xalign=0, wrap=True, max_width_chars=1, hexpand=True)
            text.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            text.add_css_class("am-detail-value")
            if tip:
                name.set_tooltip_text(tip)
                text.set_tooltip_text(tip)
            grid.attach(name, 0, index, 1, 1)
            grid.attach(text, 1, index, 1, 1)
            index += 1
        box.append(grid)

    def note(self, box, text: str):
        label = Gtk.Label(label=text, xalign=0, wrap=True, max_width_chars=1)
        label.add_css_class("am-agent-detail")
        box.append(label)

    # --- agent cards -------------------------------------------------------------------

    # --- new agents: look up on the web how to set them up ------------------------------------

    @staticmethod
    def is_new_agent(command: str) -> bool:
        """An agent this plugin knows nothing about (not in skills_ctl / mcp_ctl)."""
        return command not in skills_ctl.NATIVE and command not in mcp_ctl.SUPPORTED

    ai_mcp_updates = []              # the daily AI checks' finds (mcp_updates.Found)
    mcp_check_forced = False         # Check now ran this session (Ask AI's diagnostics use its cache)
    ai_checking_mcp = False

    def ai_check_mcp_updates(self, force: bool = False):
        """Settings › Daily AI checks: the chosen agent looks up the local MCP servers' updates on the
        web, at most once a day (minutes, in the background); the cached answer otherwise. force:
        Smart Check's Check now (also while the daily checks are off)."""
        if not ai_core.setting("ai_checks") and not force:
            if self.ai_mcp_updates:
                self.ai_mcp_updates = []
                self.refresh_overview()
            return
        if self.ai_checking_mcp:
            return
        self.ai_checking_mcp = True
        if self.page_name() == "smartcheck":
            self.fill_smart_check()                  # its Check now shows that it is busy
        installed = {a.command for a in self.agent_list if a.installed}

        def work():
            try:
                found = mcp_updates.check(installed, force=force)
            except Exception:
                found = []
            GLib.idle_add(done, found)

        def done(found):
            if isinstance(found, Exception):
                found = []
            self.ai_checking_mcp = False
            self.mcp_check_forced = self.mcp_check_forced or force    # Ask AI trusts its cache too
            if (ai_core.setting("ai_checks") or force) and [vars(f) for f in found] != [vars(f) for f in self.ai_mcp_updates]:
                self.ai_mcp_updates = found
                self.refresh_overview()
            if self.page_name() == "smartcheck":
                self.fill_smart_check()
            return False

        agent = ai_helper.chosen(installed) if force else None
        if agent is None:                       # the daily check: quietly in the background
            threading.Thread(target=work, daemon=True).start()
            return
        self.run_ai_help(_("MCP server updates"), agent,
                         [("ask", _("{0} looks for newer versions of your MCP servers").format(
                             ai_helper.name_of(agent)))],
                         lambda _step: mcp_updates.check(installed, force=True), done)

    def start_research(self, agent):
        command = agent.command
        if command in self.researching:
            return
        self.researching.add(command)
        self.refresh_overview()                      # its card says it is being looked up
        installed = {a.command for a in self.agent_list if a.installed}

        def work():
            # Always back on the main loop, so a failure (e.g. a profile that cannot be saved) never
            # leaves the agent marked as being looked up.
            try:
                result = agent_profiles.research(agent, installed)
            except Exception as error:  # noqa: BLE001 - shown as the look-up's error
                result = {"status": "failed", "error": str(error) or type(error).__name__}
            GLib.idle_add(done, result)

        def done(result):
            self.researching.discard(command)
            self.collect()
            self.refresh_overview()
            self.refresh_map()
            self.show_note(_("{0}: found out how to set up MCP servers and skills").format(agent.name)
                           if result.get("status") == "ok" else
                           _("{0}: could not find out how to set it up ({1})").format(agent.name,
                                                                                    result.get("error", "")))
            return False

        threading.Thread(target=work, daemon=True).start()

    def research_row(self, agent):
        """(label, value, tip) for the card of a new agent."""
        if agent.command in self.researching:
            return (_("Setup"), _("Looking up on the web where it keeps MCP servers and skills…"), "")
        profile = agent_profiles.load(agent.command)
        if profile is None:
            return (_("Setup"), _("Not looked up yet"),
                    _("Right-click the agent on the map: Look up on the web (an installed agent does it and uses its tokens)."))
        if profile["status"] != "ok":
            return (_("Setup"), _("Look-up failed: {0}").format(profile.get("error", "")),
                    _("Right-click the agent on the map to try again."))
        researcher = next((a.name for a in self.agent_list if a.command == profile.get("researcher")),
                          profile.get("researcher", ""))
        found = [_("MCP servers") if profile.get("mcp") else "", _("Skills") if profile.get("skills") else ""]
        value = _("Looked up on the web on {0} by {1}: {2}").format(profile.get("checked", "")[:10], researcher,
                                                                    ", ".join(f for f in found if f))
        tip = "\n".join([profile.get("notes", "")] + profile.get("sources", [])).strip()
        return (_("Setup"), value, tip)

    def fill_agent(self, box, agent, summary: bool = False):
        """The agent card's details; summary=True: its configuration only (the details
        page shows usage, plan and limits in its own summary above)."""
        command = agent.command
        info = agent_details.details_for(command)
        inv = self.inventory
        rows = []
        if agent.installed and self.is_new_agent(command):
            rows.append(self.research_row(agent))
        if not agent.installed:
            rows.append((_("Status"), _("Not installed"),
                         desktop.text("install_agent")))
        if not summary:
            rows.append((_("Plan"), info.plan, _("Your subscription, as Omarchy's usage data reports it.")))
        rows.append((_("Model"), info.model, _("The model set in the agent's settings.")))
        for provider in info.providers:
            parts = [provider.name]
            if provider.local:
                parts.append(_("local · {0}").format(provider.runtime) if provider.runtime else _("local"))
            if provider.models:
                parts.append(ngettext("1 model", "{0} models", provider.models).format(provider.models))
            rows.append((_("Provider"), " · ".join(parts), ""))
        servers = inv.agent_mcp.get(command, [])
        rows.append((_("MCP servers"), ", ".join(servers), ""))
        sets = [s for s in inv.skill_sets if s.path in inv.agent_skills.get(command, [])]
        if sets:
            count = sum(len(s.skills) for s in sets)
            rows.append((_("Skills"), ngettext("1 skill", "{0} skills", count).format(count) + " · "
                         + ", ".join(s.path for s in sets), ""))
        rows.append((_("Tools"), ", ".join(inv.agent_tools.get(command, [])),
                     _("The built-in tools the agent may use, as its settings list them.")))
        if not summary and (info.today_prompts is not None or info.today_tokens is not None):
            today = []
            if info.today_prompts is not None:
                today.append(ngettext("1 prompt", "{0} prompts", info.today_prompts).format(info.today_prompts))
            if info.today_sessions is not None:
                today.append(ngettext("1 session", "{0} sessions", info.today_sessions).format(info.today_sessions))
            if info.today_tokens:
                today.append(_("{0} tokens").format(short_number(info.today_tokens)))
            rows.append((_("Today"), " · ".join(today), ""))
        if info.total_sessions and not summary:
            total = ngettext("1 session", "{0} sessions", info.total_sessions).format(info.total_sessions)
            if info.active_days:
                total += " · " + ngettext("1 active day", "{0} active days", info.active_days).format(info.active_days)
            rows.append((_("In total"), total, ""))
        if agent.installed:
            rows.append((_("Last used"), when(info.last_used), ""))
            source = {"mise": _("with mise"), "package": _("as a package"),
                      "own": _("your own install")}.get(agent.source, "")
            rows.append((_("Installed"), " · ".join(x for x in (source, agent.version) if x), ""))
        rows.append((_("Command"), command, ""))
        rows.append((_("Settings"), info.config_dir, ""))
        self.detail_grid(box, rows)

        if summary:
            return
        if info.limits:
            heading = Gtk.Label(label=_("Limits").upper(), xalign=0)
            heading.add_css_class("am-group-heading")
            box.append(heading)
            for limit in info.limits:
                box.append(self.limit_row(limit))
        status = ""
        if command in self.refreshing:
            status = _("Updating usage…")
        elif info.usage_updated is not None:
            status = _("Usage from Omarchy, updated {0}").format(when(info.usage_updated))
        if info.usage_note and command not in self.refreshing:
            status = " · ".join(x for x in (status, info.usage_note) if x)
        if status:
            self.note(box, status)
        if not summary:
            buttons = Gtk.Box(spacing=8)
            if agent.installed and terminal_pane.program(agent.command):
                buttons.append(self.start_button(agent))
            buttons.append(self.details_button(lambda *_: self.open_agent_status(agent)))
            box.append(buttons)

    # --- runtime, MCP and skill cards ----------------------------------------------------

    def fill_runtime(self, box, rt, names, summary: bool = False):
        self.detail_grid(box, [
            (_("Status"), {"running": _("running"), "noserver": _("open, server off"), "stopped": _("installed, not running")}
             .get(graph.runtime_status(rt), _("not installed")), ""),
            (_("Address"), rt.address, ""),
            (_("Service"), rt.service, _("The user service that starts it (systemctl --user).")),
            (_("Models folder"), rt.models_dir, ""),
            (_("Used by"), ", ".join(names.get(a, a) for a in rt.agents),
             _("Agents with a provider pointing at this runtime.")),
        ])
        if rt.models and box.has_css_class("am-boxed"):
            # The details page: a heading and one row per model.
            self.settings_heading(box, ngettext("1 model", "{0} models", len(rt.models)).format(len(rt.models)))
            listbox = self.boxed_list()
            for model in rt.models:
                row = self.plain_row(model)
                row.set_title_selectable(True)
                listbox.append(row)
            box.append(listbox)
        elif rt.models:
            heading = Gtk.Label(label=ngettext("1 model", "{0} models", len(rt.models)).format(len(rt.models)).upper(),
                                xalign=0)
            heading.add_css_class("am-group-heading")
            box.append(heading)
            self.note(box, "\n".join(rt.models))
        if not summary:
            buttons = Gtk.Box(spacing=8)
            buttons.append(self.details_button(lambda *_: self.open_runtime_status(rt.key)))
            if rt.installed and llm_engine.of(rt).config:
                buttons.append(self.action_button(_("Configure for this PC"),
                                                  on_click=lambda: self.open_provider_config(rt)))
            box.append(buttons)

    def details_button(self, on_click) -> Gtk.Widget:
        """The (i) button that opens a card's full details page."""
        button = Gtk.Button(halign=Gtk.Align.START)
        content = Gtk.Box(spacing=6)
        content.append(Gtk.Image.new_from_icon_name("dialog-information-symbolic"))
        content.append(Gtk.Label(label=_("Details")))
        button.set_child(content)
        button.add_css_class("flat")
        button.add_css_class("am-small-btn")
        button.connect("clicked", on_click)
        return button

    # --- an agent started here, in its own terminal ------------------------------------------

    def start_outside(self, agent, path: str, folder: str):
        """The agent in a terminal window of its own (the desktop's terminal)."""
        ok = terminal_pane.open_outside(path, folder, agent.command)
        if not ok:
            try:
                agent_status.remember_issue(agent.command, "terminal")
            except OSError:
                pass
        self.show_notice(_("{0} opened in your terminal").format(agent.name) if ok
                         else _("No terminal found (xdg-terminal-exec)"))

    def rule_allows(self, action: str, category: str, item: str = "", agent: str = "") -> bool:
        """What may be done (Settings › What may be done, Maprisma's rules): every change asks first; a
        refusal says why (or only that it is not allowed) and nothing happens."""
        import action_rules
        text = action_rules.refusal(ai_core.setting("action_rules"), ai_core.setting("action_rule_hints") is not False,
                                    action, category, item, agent)
        if text:
            self.toast(text, 8)
            return False
        return True

    def stop_agent(self, command: str):
        """End the agent running here."""
        if not self.rule_allows("stop", "agents", command):
            return
        pane = self.sessions.get(command)
        if pane is not None:
            pane.stop()

    def confirm_stop_agent(self, command: str):
        """Ask confirmation before ending an interactive agent session started inside the window."""
        if not self.rule_allows("stop", "agents", command):
            return
        pane = self.sessions.get(command)
        if pane is None or not pane.running:
            return
        agent = next((a for a in self.inventory.agents if a.command == command), None)
        label = agent.name if agent is not None else command
        dialog = Adw.AlertDialog(
            heading=_("Stop {0}?").format(label),
            body=_("This ends {0} and any processes it started in its terminal tab.").format(label),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("stop", _("Stop"))
        dialog.set_response_appearance("stop", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, response: self.stop_agent(command) if response == "stop" else None)
        dialog.present(self.window)

    def ask_start_outside(self, agent, path: str, folder: str, anchor):
        """No vte4: ask whether to fix that (its details page shows how) or to start the
        agent in a separate terminal this time."""
        popover = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP_TIGHT)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        text = Gtk.Label(label=_("{0} cannot run inside the map yet: the vte4 package is missing.").format(agent.name),
                         xalign=0, wrap=True, max_width_chars=42)
        box.append(text)
        row = Gtk.Box(spacing=8)
        fix = Gtk.Button(label=_("Show how to fix"))
        fix.add_css_class("suggested-action")

        def show_fix(*_):
            popover.popdown()
            self.open_agent_status(agent)
        fix.connect("clicked", show_fix)
        row.append(fix)
        outside = Gtk.Button(label=_("Start in a separate terminal"))

        def start_outside(*_args):
            popover.popdown()
            ok = terminal_pane.open_outside(path, folder, agent.command)
            if not ok:
                try:
                    agent_status.remember_issue(agent.command, "terminal")
                except OSError:
                    pass
            self.show_notice(_("{0} opened in your terminal").format(agent.name) if ok
                             else _("No terminal found (xdg-terminal-exec)"))
        outside.connect("clicked", start_outside)
        row.append(outside)
        box.append(row)
        popover.set_child(box)
        popover.set_parent(anchor if anchor is not None else self.title_label)
        popover.connect("closed", lambda p: GLib.idle_add(p.unparent))
        popover.popup()

    def start_agent(self, agent, anchor=None, where: str = "here", checked: bool = False):
        """Start an agent: here (its terminal right of the cards; a running one is shown again)
        or in a terminal window of its own ("terminal"). First, whether its local model still
        fits in the graphics card's memory (start_gpu_check)."""
        if not self.rule_allows("start", "agents", agent.command):
            return
        pane = self.sessions.get(agent.command)
        if pane is not None and pane.running:
            self.show_terminal(agent.command)
            return
        path = terminal_pane.program(agent.command)
        if path is None:
            self.show_notice(_("{0} cannot be started from here").format(agent.name))
            return
        if not checked:
            self.start_gpu_check(agent, lambda: self.start_agent(agent, anchor, where, checked=True))
            return
        folder = self.agent_folder()
        if where == "terminal":
            self.start_outside(agent, path, folder)
            return
        if pane is not None:
            pane.start()
            self.show_terminal(agent.command)
            return
        if terminal_pane.vte() is None:
            try:
                agent_status.remember_issue(agent.command, "vte4")
            except OSError:
                pass
            self.ask_start_outside(agent, path, folder, anchor)
            return
        pane = terminal_pane.TerminalPane(agent, folder, self.theme.colors,
                                          on_back=lambda: self.show_view("main", save=False),
                                          on_state=lambda _p: GLib.idle_add(self.terminal_changed),
                                          on_activity=lambda command, instance: self.open_agent_activity(command, instance))
        self.sessions[agent.command] = pane
        self.right_stack.add_named(pane, f"term:{agent.command}")
        self.show_terminal(agent.command)

    def start_gpu_check(self, agent, go):
        """Before an agent starts: would loading its model go past the graphics card's memory?
        Then ask: start anyway, free the memory other local LLMs hold first, or cancel. Measured
        just now (on a thread); no local model, one in memory already, or unknown sizes: go."""
        import model_slots
        runtimes = list(self.inventory.runtimes)
        graph = self.side_map.graph

        def work():
            try:
                usage = gpu_usage.snapshot(runtimes)
                check = model_slots.start_check(f"agent:{agent.command}", agent.name, graph, runtimes, usage)
            except Exception:         # a check must never keep an agent from starting
                check = None
            GLib.idle_add(done, check)

        def done(check):
            if check is None or check.fits:
                go()
                return False
            dialog = Adw.AlertDialog(heading=_("Not enough video memory for {0}?").format(agent.name),
                                     body=model_slots.start_text(check))
            dialog.add_response("cancel", _("Cancel"))
            if check.others:
                dialog.add_response("free", _("Free GPU memory, then start"))
                dialog.set_response_appearance("free", Adw.ResponseAppearance.SUGGESTED)
                dialog.set_default_response("free")
            dialog.add_response("start", _("Start anyway"))
            dialog.set_close_response("cancel")

            def answered(_d, response):
                if response == "start":
                    go()
                elif response == "free":
                    self.free_other_gpu(check.key, go)
            dialog.connect("response", answered)
            dialog.present(self.window)
            return False

        threading.Thread(target=work, daemon=True).start()

    def free_other_gpu(self, keep: str, then):
        """Unload what the other local LLMs hold (they keep running), then `then`."""
        others = [rt for rt in self.inventory.runtimes if rt.key != keep and rt.running]
        self.show_note(_("Freeing GPU memory…"))

        def work():
            for rt in others:
                runtime_ctl.unload(rt)
            GLib.idle_add(lambda: then() and False)

        threading.Thread(target=work, daemon=True).start()

    def show_terminal(self, command: str):
        self.stack.set_visible_child_name("main")
        self.right_stack.set_visible_child_name(f"term:{command}")
        self.place_panes()
        self.update_header()
        GLib.idle_add(lambda: self.sessions[command].terminal.grab_focus() and False)

    def terminal_changed(self):
        """An agent started or ended here: its card's button and the running marks follow.
        A start that worked clears the problem an earlier one ran into."""
        for command, pane in self.sessions.items():
            if pane.running and pane.pid:
                try:
                    agent_status.forget_issue(command)
                except OSError:
                    pass
        self.running = self.running_now()
        self.update_terminal_tabs()
        self.refresh_overview()
        self.refresh_map()
        return False

    def agent_folder(self) -> str:
        """Where agents start: the folder set in Settings, else home."""
        saved = ai_core.setting("agent_folder")
        if isinstance(saved, str) and saved and os.path.isdir(os.path.expanduser(saved)):
            return os.path.realpath(os.path.expanduser(saved))
        return str(Path.home())

    def start_button(self, agent) -> Gtk.Widget:
        """Start (or Show terminal and Stop while it runs here)."""
        pane = self.sessions.get(agent.command)
        shown = pane is not None and pane.running
        if shown:
            both = Gtk.Box(spacing=6)
            both.append(self.start_button_only(agent, shown))
            stop = Gtk.Button(halign=Gtk.Align.START)
            content = Gtk.Box(spacing=6)
            content.append(Gtk.Image.new_from_icon_name("process-stop-symbolic"))
            content.append(Gtk.Label(label=_("Stop")))
            stop.set_child(content)
            stop.add_css_class("flat")
            stop.add_css_class("am-small-btn")
            stop.add_css_class("am-danger")
            stop.set_tooltip_text(_("End {0} and what it started (its MCP servers)").format(agent.name))
            stop.connect("clicked", lambda *_: self.confirm_stop_agent(agent.command))
            both.append(stop)
            return both
        return self.start_button_only(agent, shown)

    def start_button_only(self, agent, shown: bool) -> Gtk.Widget:
        """Not running here: Start here and Start in terminal. Running here: Show terminal."""
        def button(icon, label, tip, where):
            b = Gtk.Button(halign=Gtk.Align.START)
            content = Gtk.Box(spacing=6)
            content.append(Gtk.Image.new_from_icon_name(icon))
            content.append(Gtk.Label(label=label))
            b.set_child(content)
            b.add_css_class("flat")
            b.add_css_class("am-small-btn")
            b.set_tooltip_text(tip)
            b.connect("clicked", lambda w: self.start_agent(agent, w, where))
            return b

        if shown:
            return button("utilities-terminal-symbolic", _("Show terminal"),
                          _("Show the terminal {0} runs in here").format(agent.name), "here")
        both = Gtk.Box(spacing=6)
        both.append(button("utilities-terminal-symbolic", _("Start here"),
                           _("Start {0} in {1}, in a terminal in this window; Stop ends it").format(
                               agent.name, self.agent_folder()), "here"))
        both.append(button("window-new-symbolic", _("Start in terminal"),
                           _("Start {0} in {1}, in a terminal window of its own").format(
                               agent.name, self.agent_folder()), "terminal"))
        return both

    # --- new apps: programs with an MCP server, skill sets ----------------------------------------

    def new_found(self) -> tuple[list, list]:
        """(MCP programs, skill sets) found and not set up, that the add pages have not shown yet."""
        seen = ai_core.setting("seen_found")
        seen_mcp = set(seen.get("mcp", [])) if isinstance(seen, dict) else set()
        seen_skills = set(seen.get("skills", [])) if isinstance(seen, dict) else set()
        updates = self.mcp_updates()
        mcp = [c for c in self.found_mcp or [] if (not self.installed_mcp(c) or c in updates)
               and c.program not in seen_mcp]
        skills = [s for s in self.found_skills or [] if s.path not in seen_skills]
        return mcp, skills

    def mark_seen(self, kind: str):
        seen = ai_core.setting("seen_found")
        seen = seen if isinstance(seen, dict) else {}
        current = [c.program for c in self.found_mcp or []] if kind == "mcp" else \
            [s.path for s in self.found_skills or []]
        merged = sorted(set(seen.get(kind, [])) | set(current))[-500:]
        if merged != sorted(seen.get(kind, [])):
            self.save_setting(seen_found={**seen, kind: merged})
            self.refresh_overview()
            self.refresh_map()

    def check_new_apps(self):
        """On every open, in the background (both scans are cached): new programs
        with an MCP server, new skill sets from apps."""
        if self.checking_new:
            return
        self.checking_new = True
        configured = self.configured_programs()
        commands = [a.command for a in self.agent_list]
        known = [s.path for s in self.inventory.skill_sets] + \
            [str(p) for a in self.agent_list if a.installed for p in skills_ctl.skill_dirs(a.command)]
        agent_list, runtimes = list(self.agent_list), list(self.inventory.runtimes)

        def looks():
            mcp_scan.cleanup_old_cache()
            connect.prune_retired()
            for rt in (r for r in runtimes if r.installed):
                try:
                    llm_engine.of(rt).refresh(rt)      # its own state (KoboldCpp: models added since)
                except (OSError, ValueError):
                    pass
            try:
                # New versions of apps looked into before: only named (nothing is run on open);
                # looking inside them is the user's click on + MCP server.
                versions = mcp_scan.new_versions_found()
            except OSError:
                versions = []
            try:
                mcp = mcp_scan.scan(configured, commands)
            except OSError:
                mcp = self.found_mcp
            try:
                skills = skills_scan.scan(known)
            except OSError:
                skills = self.found_skills
            try:
                updates = agent_updates.check(agent_list, runtimes)     # cached, asked every 6 h at most
            except (OSError, ValueError, RuntimeError):
                updates = []
            return mcp, skills, versions, updates

        def work():
            # Whatever a scan raises, done() runs: checking_new is never left set (it would stop
            # every later look for new programs until a restart).
            try:
                found = looks()
            except Exception:
                found = (self.found_mcp, self.found_skills, [], [])
            GLib.idle_add(done, *found)

        def done(mcp, skills, versions, updates):
            self.checking_new = False
            self.updates = updates
            self.found_mcp, self.found_skills = mcp, skills
            # Shown in the hint area below the cards (refresh_overview), not as a note over them.
            self.new_versions = sorted(p.name for p in versions)
            self.refresh_overview()
            self.refresh_map()
            self.splash_found()
            page = self.page_name()
            if page == "addskills":
                self.show_found_skills()
                self.mark_seen("skills")
            elif page == "addmcp" and not self.scanning_mcp:
                self.show_found_mcp()
                self.mark_seen("mcp")
            elif page == "smartcheck":
                self.fill_smart_check()              # its updates include the map's own finds
            return False

        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def scroll_to(scroller, body, widget, focus=None):
        """Scroll a page so `widget` is at the top; focus `focus`."""
        point = widget.translate_coordinates(body, 0, 0)
        if point is not None:
            adjustment = scroller.get_vadjustment()
            adjustment.set_value(min(max(0, point[1] - 8), adjustment.get_upper() - adjustment.get_page_size()))
        if focus is not None:
            focus.grab_focus()
        return False

    def small_check(self, text: str) -> Gtk.CheckButton:
        """A check box with a label in the page's own size."""
        check = Gtk.CheckButton()
        label = Gtk.Label(label=text)
        label.add_css_class("am-detail-value")
        check.set_child(label)
        return check

    # --- the first connection: a card above the map until one is drawn ----------------------------

    def build_first_card(self) -> Gtk.Widget:
        """For someone new: how the first line is drawn, in three steps, with the Help page's animation
        on Watch how. Gone for good after the first connection (first_connection_made) or ×."""
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, visible=False)
        card.add_css_class("am-help-card")
        card.add_css_class("am-first-card")
        top = Gtk.Box(spacing=10)
        heading = Gtk.Label(label=_("Your first connection").upper(), xalign=0, hexpand=True, valign=Gtk.Align.CENTER)
        heading.add_css_class("am-setting-heading")
        top.append(heading)
        watch = Gtk.Button()
        content = Gtk.Box(spacing=6)
        content.append(Gtk.Image.new_from_icon_name("media-playback-start-symbolic"))
        content.append(Gtk.Label(label=_("Watch how")))
        watch.set_child(content)
        watch.add_css_class("am-small-btn")
        watch.add_css_class("am-control-btn")
        top.append(watch)
        close = Gtk.Button(icon_name="window-close-symbolic", valign=Gtk.Align.CENTER)
        close.add_css_class("flat")
        close.set_tooltip_text(_("Hide"))
        close.connect("clicked", lambda *_: self.first_connection_made())
        top.append(close)
        card.append(top)
        steps = [(_("Find an agent"), _("The boxes in the Agents column are the coding agents on this PC.")),
                 (_("Draw a line"), _("Press on an agent's box and drag to a local LLM, an MCP server or a skill "
                                      "folder, then let go.")),
                 (_("Check and confirm"), _("A page shows exactly what changes in the agent's settings. Connect "
                                            "writes it; Undo takes it back."))]
        row = Gtk.Box(spacing=24, homogeneous=True)
        for number, (title, text) in enumerate(steps, 1):
            step = Gtk.Box(spacing=10)
            badge = Gtk.Label(label=str(number), valign=Gtk.Align.START)
            badge.add_css_class("am-step-number")
            step.append(badge)
            words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
            head = Gtk.Label(label=title, xalign=0, wrap=True, max_width_chars=1)
            head.add_css_class("am-step-title")
            words.append(head)
            line = Gtk.Label(label=text, xalign=0, wrap=True, max_width_chars=1)
            line.add_css_class("am-step-text")
            words.append(line)
            step.append(words)
            row.append(step)
        card.append(row)
        self.first_steps_row = row          # three columns; one under the other in a narrow window
        self.narrow_map_page()
        revealer = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        card.append(revealer)

        def play(*_args):
            if revealer.get_child() is None:          # made on the first Watch how only
                # The animation is 560 px wide: in a narrow window it scrolls sideways instead of making
                # the page wider than the window.
                self.first_sketch = self.drawing_sketch()
                holder = Gtk.ScrolledWindow(propagate_natural_width=True, propagate_natural_height=True)
                holder.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
                holder.set_child(self.first_sketch)
                revealer.set_child(holder)
            revealer.set_reveal_child(True)
            self.first_sketch.start()
        watch.connect("clicked", play)
        self.first_card = card
        return card

    def update_first_card(self):
        """Shown while no line was ever drawn, nothing is connected yet and the map has an agent."""
        card = getattr(self, "first_card", None)
        if card is None:
            return
        graph_now = getattr(self.side_map, "graph", None)
        if graph_now is None or ai_core.setting("first_connection_done"):
            card.set_visible(False)
            return
        # Someone with an agent already connected to a local LLM or an MCP server needs no first steps
        # (skill folders do not count: many agents read a default one by themselves).
        connected = any(e.source.startswith("agent:") and (e.target.startswith("runtime:") or e.kind == "mcp")
                        for e in graph_now.edges)
        if connected:
            self.first_connection_made()
            return
        card.set_visible(any(n.kind == "agent" for n in graph_now.nodes))

    def first_connection_made(self):
        """The first line was drawn (or the card closed): the card goes, for good."""
        if not ai_core.setting("first_connection_done"):
            self.save_setting(first_connection_done=True)
        self.update_first_card()

    # --- the map: zoom, Show switches, selection ---------------------------------------------------------

    def zoom_map(self, direction: int):
        """−1 out, +1 in, 0 fit to width."""
        if direction == 0:
            self.side_map.fit_width()
            return
        self.side_map.set_zoom(self.side_map.zoom_step(direction))
        self.zoom_changed()

    def zoom_changed(self):
        self.zoom_label.set_label(f"{round(self.side_map.zoom * 100)} %")
        self.save_setting(map_zoom=self.side_map.zoom)

    def layout_pinned(self) -> bool:
        """Whether the map keeps its layout after Refresh and a restart (the pin right of the zoom);
        unpinned by default."""
        return ai_core.setting("map_layout_pinned") is True

    def show_layout_pin(self):
        pinned = self.layout_pinned()
        from ui_helpers import glyph_widget
        self.layout_pin.set_child(glyph_widget(PIN if pinned else PIN_OUTLINE, "", 14))
        self.layout_pin.set_tooltip_text(
            _("Layout pinned: card places, box order and folded cards stay after Refresh and a restart. "
              "Click to unpin") if pinned else
            _("Pin this layout: keep card places, box order and folded cards after Refresh and a restart "
              "(unpinned, the map starts in its default layout)"))

    def toggle_layout_pin(self):
        pinned = not self.layout_pinned()
        self.save_setting(map_layout_pinned=pinned)
        if pinned:
            self.save_map_layout()                 # what is on the map now is the layout kept
        self.show_layout_pin()

    def reset_map_layout_unless_pinned(self):
        """Refresh: unpinned, the map goes back to its default layout (pinned, it stays as it is)."""
        if not self.layout_pinned():
            self.side_map.default_layout()
            self.side_map.relayout()

    def load_map_layout(self):
        """The order of the boxes in each card, the cards moved by hand and the folded ones (Settings:
        map_layout), when the layout is pinned; unpinned, the map starts in its default layout."""
        saved = ai_core.setting("map_layout") if self.layout_pinned() else None
        saved = saved if isinstance(saved, dict) else {}
        order, cards, collapsed = saved.get("order"), saved.get("cards"), saved.get("collapsed")
        self.side_map.order = {str(k): [str(i) for i in v][:ORDER_KEEP]
                               for k, v in (order.items() if isinstance(order, dict) else ())
                               if isinstance(v, list) and all(isinstance(i, str) for i in v)}
        self.side_map.cards = {str(k): [float(v[0]), float(v[1])]
                               for k, v in (cards.items() if isinstance(cards, dict) else ())
                               if isinstance(v, list) and len(v) == 2
                               and all(isinstance(n, (int, float)) and 0 <= n < 100000 for n in v)}
        # Folded cards (open by default): group keys, a bounded list of short strings.
        self.side_map.collapsed = {k for k in (collapsed if isinstance(collapsed, list) else [])[:100]
                                   if isinstance(k, str) and 0 < len(k) <= 500}
        # The cards whose filter is on (Maprisma's used_only), and the lines' colours of Settings › Map.
        stored = ai_core.setting("map_layout")
        self.side_map.priority_columns, self.side_map.column_widths = map_columns.preferences(stored)
        used = stored.get("used_only") if isinstance(stored, dict) else None    # kept also unpinned
        self.side_map.used_only = {k for k in (used if isinstance(used, list) else [])[:100]
                                   if isinstance(k, str) and 0 < len(k) <= 500}
        look = ai_core.setting("flutter_map_layout")
        colors = look.get("line_colors") if isinstance(look, dict) else None
        self.side_map.line_colors = {str(k): v for k, v in (colors.items() if isinstance(colors, dict) else ())
                                     if isinstance(v, str) and len(v) <= 20}
        self.side_map.three_d = map_3d.enabled(look)          # Settings › Map › 3D map layout (on by default)

    def save_map_layout(self):
        self.save_setting(map_layout={"order": self.side_map.order,
                                      "priority_columns": sorted(self.side_map.priority_columns),
                                      "widths": {str(c): w for c, w in self.side_map.column_widths.items()},
                                      "cards": {k: [round(v[0]), round(v[1])] for k, v in self.side_map.cards.items()},
                                      "collapsed": sorted(self.side_map.collapsed),
                                      "used_only": sorted(self.side_map.used_only)})

    # The map's column switches, as in Maprisma: one per column, each switching its categories.
    COLUMN_CHIPS = (("mcp", N_("MCP servers"), ("mcp", "skills")), ("agents", N_("Agents"), ("agents",)),
                    ("providers", N_("Providers"), ("online", "local")), ("models", N_("Models"), ("models",)))

    def build_layer_toggles(self) -> Gtk.Widget:
        """One switch per column: shorten the map to what you are setting up."""
        row = Gtk.Box(spacing=6)
        # Why the switches changed by themselves (auto_layers: the narrow window picks its own).
        self.layers_note = Gtk.Label(xalign=1, visible=False)
        self.layers_note.add_css_class("am-line-label")
        self.layers_note.set_ellipsize(Pango.EllipsizeMode.END)
        self.layers_note.set_max_width_chars(40)
        row.append(self.layers_note)
        self.layer_buttons = {}
        for key, name, layers in self.COLUMN_CHIPS:
            button = Gtk.ToggleButton(valign=Gtk.Align.CENTER)
            content = Gtk.Box(spacing=6)
            tick = Gtk.Label(label="✓")
            content.append(tick)
            content.append(Gtk.Label(label=_(name)))
            button.set_child(content)
            button.tick = tick
            button.add_css_class("am-chip")
            button.add_css_class("am-column-chip")
            button.connect("toggled", lambda b, ls=layers: self.on_column_toggled(ls, b.get_active()))
            row.append(button)
            self.layer_buttons[key] = button
        return row

    def column_counts(self, column: int) -> tuple[int, int]:
        """A map column's (more available, found on this PC), as Maprisma's _groupAvailable/_groupFound:
        for agents and providers, the installed add-ons switched off and the catalog's not installed;
        found: those switched off whose program is on this PC."""
        if column not in (1, 2):
            return 0, 0
        def ours(kind):
            return kind == "agent" if column == 1 else kind != "agent"
        installed = {a.id for a in getattr(self, "addons", [])}
        off = {a.id for a in getattr(self, "addons", []) if ours(a.kind) and a.state == "verified"}
        catalog = {e.id for e in getattr(self, "addons_entries", None) or []
                   if (e.kind == "agent" if column == 1 else e.kind == "provider") and e.id not in installed}
        found = off & set(getattr(self, "setup_installed", None) or ())
        return len(off | catalog), len(found)

    def model_users(self) -> dict:
        """Model box id -> names of the agents that use it (their default model)."""
        built = getattr(getattr(self, "side_map", None), "graph", None)
        if built is None:
            return {}
        agents = {f"agent:{a.command}": a.name for a in self.agent_list if a.installed}
        users = {}
        for edge in built.edges:
            if edge.kind == "default" and edge.source in agents:
                users.setdefault(edge.target, []).append(agents[edge.source])
        return users

    def item_name(self, node_id: str) -> str:
        key, _sep, ident = node_id.partition(":")
        if key == "agent":
            return next((a.name for a in self.agent_list if a.command == ident), ident)
        if key == "runtime":
            return next((r.name for r in self.inventory.runtimes if r.key == ident), ident)
        built = getattr(self.side_map, "graph", None)
        node = next((n for n in built.nodes if n.id == node_id), None) if built is not None else None
        return node.label if node is not None else ident

    def update_layer_toggles(self):
        """Ticked = its column is on; greyed out while what it needs is off."""
        on = self.map_view.layers
        self.updating_layers = True
        for key, _name, layers in self.COLUMN_CHIPS:
            button = self.layer_buttons[key]
            active = any(layer in on for layer in layers)
            button.set_active(active)
            button.tick.set_visible(active)
            usable = any(not graph.REQUIRES.get(layer) or any(n in on for n in graph.REQUIRES[layer])
                         for layer in layers)
            button.set_sensitive(usable)
            button.set_tooltip_text(None if usable else
                                    _("Needs Agents") if key == "mcp" else _("Needs Online providers or Local LLMs"))
        self.updating_layers = False

    def on_column_toggled(self, column_layers, active: bool):
        if self.updating_layers:
            return
        layers = set(self.map_view.layers)
        layers.update(column_layers) if active else layers.difference_update(column_layers)
        if not graph.effective_layers(layers):
            self.update_layer_toggles()   # keep at least one category on
            return
        self.side_map.set_layers(layers)
        self.set_selection([i for i in self.selection if i in set(self.map_view.selected)])
        self.update_layer_toggles()
        if not self.narrow_window():     # the narrow window chooses its own (auto_layers)
            self.save_setting(map_layers=[l for l in graph.LAYERS if l in layers])

    def on_layer_toggled(self, layer: str, active: bool):
        self.on_column_toggled((layer,), active)

    def on_map_selection(self, nodes):
        """A click in either map."""
        self.set_selection([n.id for n in nodes])

    def update_selection_labels(self):
        by_id = {n.id: n for n in self.map_view.graph.nodes} if self.map_view.graph else {}
        nodes = [by_id[i] for i in self.selection if i in by_id]
        # With an agent selected, a click on a model of its local LLMs makes it the agent's model.
        pick_hint = " · " + _("click a model of its local LLM to use it") \
            if any(n.kind == "agent" for n in nodes) else ""
        # Its lines that can be moved or removed carry an orange hook: say what to do with them.
        hook_hint = " · " + _("drag an orange hook to move or remove a connection (hover it to see what it does)") \
            if nodes and self.side_map.hooked_edges() else ""
        if nodes:
            # Short, beside Clear selection; what can be done with it is in the tooltip.
            self.side_filter.set_label(_("Selected: {0}").format(", ".join(n.label for n in nodes)))
            self.side_filter.set_tooltip_text(_("Selected: {0} · hold Shift and click to add or remove one")
                                              .format(", ".join(n.label for n in nodes)) + pick_hint + hook_hint)
            self.map_show_all.set_visible(True)
            return
        else:
            self.side_filter.set_label("")          # as in Maprisma: no hint line over the map
        self.side_filter.set_tooltip_text(self.side_filter.get_label() or None)
        self.map_show_all.set_visible(bool(nodes))

    def batteries_past_reset(self):
        """A limit's reset time passed (its record not written since): that agent's battery again,
        without the limit from before the reset."""
        now = dt.datetime.now(dt.timezone.utc)
        due = [c for c, (when, _limits) in getattr(self, "battery_resets", {}).items() if when <= now]
        for command in due:
            self.set_agent_battery(command, self.battery_resets[command][1], show=False)
        if due:
            self.show_batteries()

    def set_agent_battery(self, command: str, limits, show: bool = True):
        """One online agent's battery from its limits (also after its details page read new ones)."""
        if not hasattr(self, "agent_batteries"):
            self.agent_batteries = {}
        if not hasattr(self, "battery_resets"):
            self.battery_resets = {}
        batteries = self.agent_batteries
        when = agent_details.next_reset(limits)
        if when is not None:
            self.battery_resets[command] = (when, limits)
        else:
            self.battery_resets.pop(command, None)
        levels = agent_details.warn_levels()
        level = agent_details.battery(limits, levels=levels)
        if level is not None:
            batteries[f"agent:{command}"] = (*level, agent_details.battery_tip(limits))
        else:
            batteries.pop(f"agent:{command}", None)
        for limit in agent_details.red_limits(limits, levels=levels):
            stamp = limit.resets_at.isoformat() if limit.resets_at is not None else dt.date.today().isoformat()
            body = _("{0}: {1} % used").format(limit.label or _("Limit"), round(limit.percent * 100))
            if limit.resets_at is not None:
                moment = limit.resets_at.astimezone() if limit.resets_at.tzinfo else limit.resets_at
                body += ", " + _("resets {0}").format(moment.strftime("%a %H:%M"))
            self.warn_red(f"limit:{command}:{limit.label}:{stamp}", command, body)
        if show:
            self.show_batteries()

    RED_FILE = Path.home() / ".local/state/ai-agents-map/red-notified.json"

    def warn_red(self, key: str, command: str, body: str):
        """A desktop notification when an agent turns red (Settings › Costs): once per limit and reset,
        or per day for a cost; what was shown is kept, so a restart doesn't show it again."""
        if not ai_core.setting("warn_notify"):
            return
        shown = agent_details.read_json(self.RED_FILE) if self.RED_FILE.exists() else {}
        if not isinstance(shown, dict) or key in shown:
            return
        today = dt.date.today()
        shown = {k: v for k, v in shown.items() if isinstance(v, str) and v >= (today - dt.timedelta(days=8)).isoformat()}
        shown[key] = today.isoformat()
        try:
            self.RED_FILE.parent.mkdir(parents=True, exist_ok=True)
            ai_core.atomic_write(self.RED_FILE, json.dumps(shown, indent=1) + "\n")
        except OSError:
            return                        # not kept: rather no notification than one at every look
        agent = next((a for a in self.agent_list if a.command == command), None)
        # Title and body as plain text (ai_core.plain_text): a limit's label comes from the agent's usage record.
        note = Gio.Notification.new(ai_core.plain_text(_("{0} is in the red").format(agent.name if agent else command), 80))
        note.set_body(ai_core.plain_text(body, 300))
        self.send_notification(f"red-{command}", note)

    def show_batteries(self):
        """Online agents' limits and running local LLMs' free GPU memory, on the map and Setup's cards."""
        self.batteries = {**getattr(self, "agent_batteries", {}), **getattr(self, "gpu_batteries", {})}
        self.side_map.set_batteries(self.batteries)

    COST_EVERY = 60          # seconds between looks at what agents paid per token spent today

    def update_costs(self, force: bool = False):
        """Agents paid per token (agent_status.pays_per_token: an API key, no plan limits) show today's
        cost at API prices where a battery would be, on the map and on their card; read from their
        session files in the background, at most every COST_EVERY seconds."""
        now = time.monotonic()
        if getattr(self, "costs_busy", False) or (not force and now - getattr(self, "costs_at", -1e9) < self.COST_EVERY):
            return
        infos = getattr(self, "agent_infos", {})
        paying = [c for c, info in infos.items()
                  if f"agent:{c}" not in self.agent_batteries and agent_status.pays_per_token(c, info)]
        self.costs_at, self.costs_busy = now, True
        currency, limit = ai_core.setting("cost_currency"), ai_core.setting("cost_limit")   # Settings › Costs
        yellow, red = agent_details.warn_levels()

        def work():
            found = {}
            for command in paying:
                usd = agent_status.cost_today(command)
                if usd is not None:
                    found[command] = usd
            rate = plugin_costs.usd_per_eur(fetch=netfetch.fetch) if currency == "eur" and found else None
            GLib.idle_add(done, found, rate)

        def done(found, rate):
            self.costs_busy = False
            self.cost_rate = rate[0] if rate else None
            limit_text = plugin_costs.cost_text(limit * (self.cost_rate or 1) if currency == "eur" and self.cost_rate
                                                else limit, currency, self.cost_rate)
            self.agent_costs = {}
            for command, usd in found.items():
                text = plugin_costs.cost_text(usd, currency, self.cost_rate)
                self.agent_costs[f"agent:{command}"] = (
                    _("{0} today").format(text),
                    _("Paid per token, with no plan limits: about {0} today at API prices "
                      "(estimated from the tokens of its sessions active today).").format(text) + "\n"
                    + _("A day's limit: {0} (Settings › Costs).").format(limit_text),
                    plugin_costs.cost_colour(usd, limit, currency, self.cost_rate, yellow, red))
                if self.agent_costs[f"agent:{command}"][2] == "red":
                    self.warn_red(f"cost:{command}:{dt.date.today().isoformat()}", command,
                                  _("About {0} today, {1} % of the day's limit ({2}).").format(
                                      text, round(100 * plugin_costs.in_currency(usd, currency, self.cost_rate)[0] / limit),
                                      limit_text))
            self.side_map.set_costs(self.agent_costs)
            return False

        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def read_map_facts():
        """On a worker: what the map shows, read afresh (agents, local LLMs, each agent's details) for
        refresh_map(facts=…) on the GTK thread (Show on map / Fix on map)."""
        found = agents.list_agents()
        runtimes = inventory.collect(found)
        commands = [a.command for a in found if a.installed]
        try:
            stamp = (inventory.models_stamp(runtimes.runtimes), agents.install_stamp(),
                     agent_details.setup_stamp(commands))
        except Exception:
            stamp = None
        return found, runtimes, {c: agent_details.details_for(c) for c in commands}, stamp

    def refresh_map(self, facts=None):
        if facts is None and (getattr(self, "main_tab", "map") == "projects"
                              or not getattr(self, "tab_decided", True)):
            # On the Projects tab the map is not drawn again (its scans wait until it shows); what
            # the projects need from it (agents and local LLMs changed) is passed on.
            self.map_stale = True
            self.projects_map_changed()
            return
        self.map_generation = getattr(self, "map_generation", 0) + 1   # newer than any read on its way
        self.limits_seeded = True
        if facts is not None:
            self.agent_list, self.inventory, details = facts[:3]
            if len(facts) > 3:
                self.models_stamp = facts[3]          # read with them: the next poll sees no change
            self.configured_now = None
        else:
            details = {a.command: agent_details.details_for(a.command) for a in self.agent_list if a.installed}
        # Online agents' limits (a session, a week…): a battery on the map's box and on Setup's card.
        self.agent_batteries = {}
        for command, info in details.items():
            self.set_agent_battery(command, info.limits, show=False)
        self.show_batteries()
        self.agent_infos = details
        self.update_costs(force=True)
        labels = {"skills": lambda n: ngettext("1 skill", "{0} skills", n).format(n),
                  "more": lambda n: _("+{0} more").format(n),
                  "running": lambda n: _("running") if n == 1 else _("{0} running").format(n),
                  "in_use": lambda names: _("in use · {0}").format(names),
                  "server_off": _("server off")}
        # Only what is set up: adding, updating and removing happen on Setup.
        built = graph.build(self.agent_list, details, self.inventory, labels, link_hints.load(), self.running,
                            self.available_items())
        headers = [_("MCP servers · skills"), _("Agents"), _("LLM providers"), _("Models")]
        for view in (self.side_map,):
            # Card titles by group key ("cloud": the online providers' card; "online": the online
            # models' card detail).
            view.group_titles = {"mcp": _("Local MCP servers"), "mcp-online": _("Online MCP servers"),
                                 "skills": _("Skills"), "online": _("Online"),
                                 "agents": _("Online agents"), "agents-local": _("Local agents"),
                                 "cloud": _("Online providers"), "local": _("Local LLMs"),
                                 "models": _("Models")}
            view.missing = self.map_missing(built)     # switched on, not installed: rows in their cards
            view.add_model_runtimes = {r.key for r in self.inventory.runtimes
                                       if r.installed and llm_engine.of(r).models_page}
            view.set_graph(built, headers)
            view.set_layers(self.map_view.layers)
        ids = {n.id for n in built.nodes}
        self.set_selection([i for i in self.selection if i in ids])
        self.update_first_card()
        self.side_map.set_used_in(main_tabs.used_in(getattr(self, "project_summary", None)))
        self.projects_map_changed()      # the next project list looks at agents and runtimes again

    def show_splash(self, over=None):
        """The first open: what is on this PC, kind by kind (splash.py), while the scans run."""
        import splash
        self.splash_shown = True
        display = Gdk.Display.get_default()
        icon = desktop.app_id() if display is not None and \
            Gtk.IconTheme.get_for_display(display).has_icon(desktop.app_id()) else "system-search-symbolic"
        self.splash = splash.Splash(desktop.app_name(), icon, [
            ("agents", _("Agents")), ("local", _("Local LLMs")), ("mcp", _("MCP servers")), ("skills", _("Skills"))])
        (over or self.card_frame).add_overlay(self.splash.widget)
        self.splash_counted = False        # open_content counts once collect has run

    def splash_counts(self):
        """The agents and local LLMs found (collect has run): their rows get ✓ and the number."""
        self.splash_counted = True
        agents_found = sum(1 for a in self.agent_list if a.installed)
        llms_found = sum(1 for r in self.inventory.runtimes if r.installed)
        GLib.timeout_add(350, lambda: self.splash.step("agents", agents_found))
        GLib.timeout_add(550, lambda: self.splash.step("local", llms_found))
        if not self.checking_new and self.found_mcp is not None:
            self.splash_found()

    def splash_found(self):
        """The background scan is done: the splash shows the MCP servers and skills, then fades."""
        shown = getattr(self, "splash", None)
        if shown is None or shown.gone or shown.finished:
            return
        available = self.available_items()
        loose = {kind: sum(1 for item in available if item[0] == kind) for kind in ("mcp", "skills")}
        servers = len(self.inventory.mcp) + len(self.available_mcp())
        skill_sets = len(self.inventory.skill_sets) + len(self.found_skills or [])
        for key, count in (("mcp", servers), ("skills", skill_sets)):
            shown.step(key, count, _("{0} not connected").format(loose[key]) if loose[key] else "")
        shown.finish(_("Faded boxes on the map are on this PC but not connected: draw a line from an agent "
                       "to one.") if available else "")

    def available_items(self) -> list:
        """What is on this PC that no agent uses yet, for graph.build: the MCP servers Asterism knows
        (mcp_library) and the programs found with one, the skill sets found (skills_scan)."""
        items = [("mcp", m.id, m.id, _("not connected")) for m in self.inventory.mcp if not m.agents]
        items += [("mcp", c.name, c.name, _("not connected")) for c in self.available_mcp()]
        for skill_set in self.found_skills or []:
            count = len(skill_set.skills)
            items.append(("skills", skill_set.path, skill_set.path,
                          ngettext("1 skill", "{0} skills", count).format(count) + " · " + _("not connected")))
        return items

    # --- views -----------------------------------------------------------------

    def on_view_button(self, button, name: str):
        """Map or Setup, from any page (a click on the one in view keeps it in view)."""
        if self.updating_buttons:
            return
        guide_navigation.abandon_handoffs(self)
        if name == "setup":
            self.open_my_setup()
        elif self.page_name() == "connect":
            self.close_connect(navigate=False)  # also drops the line being drawn
            self.show_view("main", save=False)  # the header chooses Map, not a guided Back
        elif self.page_name() != "main":
            self.close_setup()
        self.update_header()

    updating_buttons = False

    def show_view(self, name: str, save: bool = True):
        name = name if name in ai_core.VIEWS else "main"
        self.view = name
        if name == "main" and getattr(self, "main_tab", "map") == "projects":
            # Back from a page over the Projects tab (Reports, a closed page): the tab it covered.
            self.show_page("projects")
            self.update_header()
            return
        self.show_page(name)
        self.update_header()
        if save and ai_core.start_view() == "last":
            try:
                ai_core.update_settings(last_view=name)
            except OSError:
                pass

    def update_header(self):
        page = self.page_name()
        # Every header button (Map, Setup, the legend, add-ons, Help, Settings) stays visible and
        # usable on every page; Map or Setup is highlighted while it is in view.
        if getattr(self, "map_heading", None) is not None:
            self.map_heading.set_visible(page == "main")
        self.updating_buttons = True
        for name, button in self.view_buttons.items():
            button.set_active(name == page)
        self.updating_buttons = False
        # The legend only on the AI Map (Maprisma) and while the header has room (update_header_layout),
        # Reports marked while it is shown.
        if getattr(self, "legend_button", None) is not None:
            self.legend_button.set_visible(getattr(self, "main_tab", "map") == "map"
                                           and (getattr(self, "header_level", 0) or 0) < 3)
            self.queue_header_layout()
        reports = getattr(self, "reports_button", None)
        if reports is not None:
            (reports.add_css_class if page == "reports" else reports.remove_css_class)("am-header-on")
        self.update_main_tabs()

    # --- health check: what works, what to fix, what this setup is good for --------------------------

    def build_health_page(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP)
        header = Gtk.Box(spacing=8)
        back = self.back_button(lambda: self.close_health(), _("Back (Backspace, Esc)"))
        header.append(back)
        title = Gtk.Label(label=_("Open problems").upper(), xalign=0, hexpand=True)   # and updates, suggestions
        title.add_css_class("am-section-title")
        header.append(title)
        again = Gtk.Button(label=_("Check again"))
        again.add_css_class("am-small-btn")
        again.connect("clicked", lambda *_: self.run_health(show=True))
        header.append(again)
        page.append(header)
        rule = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        rule.add_css_class("am-settings-rule")
        page.append(rule)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP)
        self.health_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP)
        self.health_body.add_css_class("am-settings")
        content.append(self.health_body)
        # Below the problems: what is new (on this PC, versions), each with its button (overview_hints).
        self.hints_heading = Gtk.Label(label=_("Updates and suggestions").upper(), xalign=0, visible=False)
        self.hints_heading.add_css_class("am-setting-heading")
        content.append(self.hints_heading)
        content.append(self.hint_area)
        page.append(self.page_scroller(content))
        return page

    def update_problem_button(self):
        """The header's "!" shows while something needs fixing, never on an empty map (a clean
        Asterism with nothing switched on yet: there is nothing to check)."""
        report = self.health_report
        problems = report.warn if report is not None and not self.map_empty else 0
        hints = 0
        child = self.hint_area.get_first_child() if getattr(self, "hint_area", None) is not None else None
        while child is not None:
            hints += 1
            child = child.get_next_sibling()
        self.hints_heading.set_visible(hints > 0)
        # Maprisma's status symbol: shown once there is a report (never on an empty map); red for something
        # to fix, yellow for tips and updates, green when all is fine.
        self.set_header_wanted(self.problem_button, report is not None and not self.map_empty)
        icon = "dialog-error-symbolic" if problems else "dialog-warning-symbolic" if hints else "object-select-symbolic"
        self.problem_button.set_child(Gtk.Image.new_from_icon_name(icon))
        for css, on in (("am-status-red", problems > 0), ("am-status-yellow", not problems and hints > 0),
                        ("am-status-green", not problems and not hints)):
            (self.problem_button.add_css_class if on else self.problem_button.remove_css_class)(css)
        parts = ([ngettext("1 open problem", "{0} open problems", problems).format(problems)] if problems else []) + \
                ([ngettext("1 suggestion", "{0} suggestions", hints).format(hints)] if hints else [])
        self.problem_button.set_tooltip_text(" · ".join(parts) + " — " + _("Open") if parts else _("All fine"))

    def open_health(self):
        # Where it was opened from (the update page, a terminal, Settings…): Back returns there.
        here = (self.stack.get_visible_child_name(), self.right_stack.get_visible_child_name())
        if here != ("main", "health"):
            self.health_from = here
        self.show_page("health")
        self.update_header()
        if self.health_report is not None:
            self.fill_health(self.health_report)
        self.run_health(show=True)

    def close_health(self):
        """Back (button, Backspace, Esc): the page it was opened from."""
        outer, inner = getattr(self, "health_from", None) or ("main", "map")
        self.health_from = None
        if outer != "main" and self.stack.get_child_by_name(outer) is not None:
            self.stack.set_visible_child_name(outer)
        elif inner and inner not in ("map", "health") and self.right_stack.get_child_by_name(inner) is not None \
                and not (inner == "install" and self.installing is None):
            self.stack.set_visible_child_name("main")
            self.right_stack.set_visible_child_name(inner)
        else:
            self.show_view("main", save=False)
            return
        self.place_panes()
        self.update_header()
        command = inner[5:] if outer == "main" and inner and inner.startswith("term:") else ""
        if command in getattr(self, "sessions", {}):
            GLib.idle_add(lambda: self.sessions[command].terminal.grab_focus() and False)

    def run_health(self, show: bool = False):
        """In the background: the agents' and local LLMs' own setup checks, the PC, then health.check."""
        if self.health_running:
            self.health_again = True        # the setup changed meanwhile: check once more when this one ends
            return
        self.health_running = True
        self.health_again = False
        if show and self.health_report is None:
            while (child := self.health_body.get_first_child()) is not None:
                self.health_body.remove(child)
            self.note(self.health_body, _("Looking at the setup…"))
        agent_list, inv = list(self.agent_list), self.inventory
        built = self.side_map.graph

        def work():
            hints = link_hints.load()
            names = {a.command: a.name for a in agent_list}
            details, agent_checks, runtime_checks = {}, {}, {}
            for agent in agent_list:
                if not agent.installed:
                    continue
                try:
                    details[agent.command] = agent_details.details_for(agent.command)
                    agent_checks[agent.command] = agent_status.agent_checks(
                        agent, details[agent.command], agent_details.usage_record(agent.command), inv, hints,
                        agent_status.login_state(agent.command), issue=agent_status.load_issues().get(agent.command))
                except Exception:          # one agent's odd settings must not stop the check
                    pass
            for rt in inv.runtimes:
                if rt.installed:
                    try:
                        runtime_checks[rt.key] = agent_status.runtime_checks(rt, hints, names, None)
                    except Exception:
                        pass
            pc = health.pc_info([rt.models_dir for rt in inv.runtimes if rt.installed and rt.models_dir])
            report = health.check(agent_list, details, inv, built, pc, agent_checks, runtime_checks, hints)
            GLib.idle_add(done, report)

        def done(report):
            self.health_running = False
            self.health_report = report
            self.update_problem_button()
            self.update_column_status(report)
            if getattr(self, "health_again", False):
                GLib.idle_add(lambda: self.run_health() and False)
            if self.page_name() == "setup":
                self.refill_setup_health()
            if self.page_name() == "health":
                self.fill_health(report)
            return False

        threading.Thread(target=work, daemon=True).start()

    def fill_health(self, report):
        """Open problems only (what needs fixing), each with the way to where it is fixed; tips and
        what works are on the cards themselves now."""
        body = self.health_body
        while (child := body.get_first_child()) is not None:
            body.remove(child)
        problems = [f for area in report.areas for f in area.findings if f.level == "warn"]
        first = getattr(self, "health_column", None)        # opened from a column's state symbol
        problems.sort(key=lambda f: f.column != first)
        self.health_column = None
        if not problems:
            body.append(self.status_hero("ok", _("Nothing to fix."), _("Everything set up and working")))
            self.ai_help_row(body)
            return
        body.append(self.status_hero("missing", ngettext("1 open problem", "{0} open problems",
                                                         len(problems)).format(len(problems)),
                                     _("Each one opens where it is fixed.")))
        listbox = self.boxed_list()
        for finding in problems:
            listbox.append(self.finding_list_row(finding))
        body.append(listbox)
        self.ai_help_row(body)

    def section_in(self, body, title: str):
        self.settings_heading(body, title)

    def use_tile(self, use) -> Gtk.Widget:
        tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP_TIGHT)
        tile.add_css_class("card")
        tile.add_css_class("am-use-tile")
        top = Gtk.Box(spacing=8)
        icon = Gtk.Label(label=use.icon)
        icon.add_css_class("am-use-icon")
        top.append(icon)
        title = Gtk.Label(label=use.title, xalign=0, hexpand=True, wrap=True, max_width_chars=1)
        title.add_css_class("am-agent-name")
        top.append(title)
        pill = Gtk.Label(label={"ready": _("Ready"), "almost": _("Almost"), "missing": _("Not yet")}[use.level])
        pill.add_css_class("am-use-pill")
        pill.add_css_class(f"am-use-{use.level}")
        pill.set_valign(Gtk.Align.START)
        top.append(pill)
        tile.append(top)
        blurb = Gtk.Label(label=use.blurb, xalign=0, wrap=True, max_width_chars=1)
        blurb.add_css_class("am-agent-detail")
        tile.append(blurb)
        if use.have:
            have = Gtk.Label(label="✓ " + ", ".join(use.have[:5]), xalign=0, wrap=True, max_width_chars=1)
            have.add_css_class("am-use-have")
            tile.append(have)
        for step in use.steps[:2]:
            tile.append(self.finding_row(step, compact=True))
        return tile

    def finding_list_row(self, finding) -> Adw.ActionRow:
        """A finding in an area's list: mark, title, what to do, and its action button."""
        row = self.plain_row(finding.title, finding.text or "")
        mark = Gtk.Label(label={"ok": "✓", "hint": "→", "warn": "!"}[finding.level])
        mark.add_css_class("am-finding-mark")
        mark.add_css_class({"ok": "am-state-ok", "hint": "am-state-hint", "warn": "am-state-missing"}[finding.level])
        row.add_prefix(mark)
        label = self.health_action_label(finding.action)
        if label:
            button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
            button.connect("clicked", lambda *_, a=finding.action: self.health_action(a))
            row.add_suffix(button)
        return row

    def finding_row(self, finding, compact: bool = False) -> Gtk.Widget:
        row = Gtk.Box(spacing=10)
        row.add_css_class("am-finding")
        mark = Gtk.Label(label={"ok": "✓", "hint": "→", "warn": "!"}[finding.level])
        mark.add_css_class("am-finding-mark")
        mark.add_css_class({"ok": "am-state-ok", "hint": "am-state-hint", "warn": "am-state-missing"}[finding.level])
        mark.set_valign(Gtk.Align.START)
        row.append(mark)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1, hexpand=True)
        title = Gtk.Label(label=finding.title, xalign=0, wrap=True, max_width_chars=1)
        title.add_css_class("am-finding-title")
        text.append(title)
        if finding.text:
            detail = Gtk.Label(label=finding.text, xalign=0, wrap=True, max_width_chars=1)
            detail.add_css_class("am-agent-detail")
            text.append(detail)
        row.append(text)
        label = self.health_action_label(finding.action)
        if label:
            button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
            button.add_css_class("am-small-btn")
            button.connect("clicked", lambda *_, a=finding.action: self.health_action(a))
            row.append(button)
        return row

    def health_action_label(self, action) -> str:
        if not action:
            return ""
        kind = action[0]
        if kind in ("models", "runtime", "install"):
            rt = next((r for r in self.inventory.runtimes if r.key == action[1]), None)
            if rt is None or (kind == "install" and rt.installed) or (kind == "models" and not rt.installed):
                return ""
        return {"details": _("Details"), "runtime": _("Details"), "models": _("Models…"), "install": _("Install…"),
                "setup": _("Setup"), "link": _("Map"), "firstagent": _("Get started"),
                "addmcp": _("Add MCP server"), "addskills": _("Add skills"), "reorganize": _("Tidy up…")}.get(kind, "")

    def health_action(self, action):
        kind = action[0]
        if kind == "setup":
            self.open_my_setup()
            return
        if kind == "firstagent":
            self.open_first_agent()
            return
        if kind == "link":                       # the map, its broken line lit (both ends selected)
            self.close_setup()
            self.set_selection([node for node in action[1:] if node])
            return
        if kind == "details":
            agent = next((a for a in self.agent_list if a.command == action[1]), None)
            if agent is not None:
                self.open_agent_status(agent)
        elif kind == "runtime":
            self.open_runtime_status(action[1])
        elif kind in ("models", "install"):
            rt = next((r for r in self.inventory.runtimes if r.key == action[1]), None)
            if rt is None:
                return
            if kind == "install":
                self.open_install(rt, "install")
                return
            self.open_models(rt)
            if len(action) > 2 and action[2]:
                self.models_search.set_text(action[2])
                self.search_models()
        elif kind == "addmcp":
            self.open_add_mcp()
            if len(action) > 1 and action[1]:
                self.add_tab_buttons["web"].set_active(True)
                self.add_query.set_text(action[1])
                self.search_mcp()
        elif kind == "addskills":
            self.open_add_skills()
        elif kind == "reorganize":
            self.open_reorganize()

    # --- background jobs: downloads and installs go on when their page is left ------------------------

    def job_detail(self, job) -> str:
        percent = f"{round(job.fraction * 100)} %"
        if job.state == "running":
            return " · ".join(part for part in (percent, job.text) if part)
        if job.state == "waiting":
            return _("Connection lost · trying again in {0} s (it goes on where it stopped)").format(job.retry_in)
        if job.state == "interrupted":
            return _("Interrupted at {0} · Continue goes on where it stopped").format(percent)
        if job.state == "failed":
            return _("Failed: {0}").format(job.error)
        if job.state == "stopped":
            return _("Stopped at {0}").format(percent)
        return _("Done")

    def job_changed(self, job):
        """A job moved on (from its thread, through the main loop)."""
        if getattr(self, "jobs_box", None) is None:
            return False
        self.render_jobs()
        state = self.models_state
        if state is not None and state.get("job") == job.id and self.page_name() == "models":
            self.models_bar.set_fraction(job.fraction)
            self.models_status.set_label(self.job_detail(job))
            self.update_model_buttons()
        info = self.installing
        if info is not None and info.get("job") == job.id:
            self.install_bar.set_fraction(job.fraction)
            self.install_status.set_label(self.job_detail(job))
        return False

    def render_jobs(self):
        """The main page's job lines: rebuilt when a job comes, goes or changes state,
        otherwise only their text and bar move."""
        # A job its own page shows (install, models) with its bar there: no second bar above it.
        page = self.page_name() if getattr(self, "stack", None) is not None else ""
        own = (getattr(self, "installing", None) or {}).get("job") if page == "install" else \
            (getattr(self, "models_state", None) or {}).get("job") if page == "models" else None
        shown = [j for j in self.jobs.shown() if own is None or j.id != own]
        layout = [(j.id, j.state) for j in shown]
        if layout != self.job_layout:
            self.job_layout = layout
            while (child := self.jobs_box.get_first_child()) is not None:
                self.jobs_box.remove(child)
            self.job_rows = {}
            for job in shown:
                self.jobs_box.append(self.job_row(job))
        for job in shown:
            row = self.job_rows.get(job.id)
            if row is not None:
                row[1].set_label(self.job_detail(job))
                row[2].set_fraction(job.fraction)
        self.jobs_box.set_visible(bool(shown))

    def job_row(self, job) -> Gtk.Widget:
        row = Gtk.Box(spacing=10)
        row.add_css_class("am-job")
        row.add_css_class(f"am-job-{job.state}")
        icons = {"running": "⬇" if job.kind != "install" else "⚙", "waiting": "⟳", "interrupted": "⏸",
                 "failed": "⚠", "stopped": "⏹", "done": "✓"}
        mark = Gtk.Label(label=icons.get(job.state, "•"))
        mark.add_css_class("am-job-mark")
        row.append(mark)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        title = Gtk.Label(label=job.title, xalign=0)
        title.add_css_class("am-agent-name")
        title.set_ellipsize(Pango.EllipsizeMode.END)
        text.append(title)
        detail = Gtk.Label(label=self.job_detail(job), xalign=0)
        detail.add_css_class("am-agent-detail")
        detail.set_ellipsize(Pango.EllipsizeMode.END)
        text.append(detail)
        bar = Gtk.ProgressBar(fraction=job.fraction)
        bar.add_css_class("am-progress")
        bar.set_visible(job.state in ("running", "waiting", "interrupted", "stopped"))
        text.append(bar)
        row.append(text)
        buttons = []
        if job.active:
            if job.kind in ("model", "pull") and job.target.startswith("runtime:"):
                buttons.append((_("Show"), lambda j=job: self.show_job(j)))
            buttons.append((_("Stop"), lambda j=job: self.jobs.stop(j.id)))
        else:
            if job.spec is not None and job.state in ("interrupted", "failed", "stopped"):
                buttons.append((_("Continue") if job.state == "interrupted" else _("Try again"),
                                lambda j=job: self.continue_job(j)))
            buttons.append((_("Discard") if job.state == "interrupted" else _("Dismiss"),
                            lambda j=job: (self.jobs.discard(j.id), self.render_jobs())))
        for label, action in buttons:
            button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
            button.add_css_class("am-small-btn")
            button.connect("clicked", lambda _b, a=action: a())
            row.append(button)
        self.job_rows[job.id] = (row, detail, bar)
        return row

    def continue_job(self, job):
        if self.jobs.active(job.target):
            self.show_note(_("Something else runs for it right now; try again when it is done."))
            return
        if job.kind in ("model", "pull"):
            self.start_model_job(job.spec, replaces=job.id)
        else:
            self.start_install_job(job.spec, replaces=job.id)
        self.render_jobs()

    def show_job(self, job):
        """Show: the models page of its local LLM, following the download."""
        rt = next((r for r in self.inventory.runtimes if f"runtime:{r.key}" == job.target), None)
        if rt is None:
            return
        self.open_models(rt)
        if self.models_state is not None:
            self.models_state["job"] = job.id
            self.job_changed(job)

    def dismiss_done_job(self, job_id: str):
        job = self.jobs.find(job_id)
        if job is not None and job.state == "done":
            self.jobs.discard(job_id)
            self.render_jobs()
        return False

    # --- installing local LLMs (right-click → Install… / Update… / Model folder… / Uninstall…) --------

    def build_install_page(self) -> Gtk.Widget:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP)
        header = Gtk.Box(spacing=8)
        back = self.back_button(lambda: self.close_install(), _("Back without changing anything (Backspace, Esc)"))
        header.append(back)
        self.install_title = Gtk.Label(xalign=0, hexpand=True)
        self.install_title.add_css_class("am-section-title")
        header.append(self.install_title)
        page.append(header)
        rule = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        rule.add_css_class("am-settings-rule")
        page.append(rule)
        self.install_intro = Gtk.Label(xalign=0, wrap=True, max_width_chars=1)
        self.install_intro.add_css_class("am-detail-value")
        page.append(self.install_intro)
        self.install_form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP)
        self.install_form.add_css_class("am-settings")
        page.append(self.install_form)
        self.install_bar = Gtk.ProgressBar(show_text=False)
        self.install_bar.add_css_class("am-progress")
        page.append(self.install_bar)
        self.install_status = Gtk.Label(xalign=0, wrap=True, max_width_chars=1)
        self.install_status.add_css_class("am-agent-detail")
        page.append(self.install_status)
        # The choices right under the progress, on the right: Cancel (Stop while it runs), then the action.
        buttons = Gtk.Box(spacing=ai_core.GAP_INLINE, halign=Gtk.Align.END)
        self.install_cancel = Gtk.Button(label=_("Cancel"))
        self.install_cancel.add_css_class("am-action-btn")
        self.install_cancel.connect("clicked", lambda *_: self.cancel_install())
        buttons.append(self.install_cancel)
        self.install_ok = Gtk.Button()
        self.install_ok.add_css_class("am-action-btn")
        self.install_ok.add_css_class("am-primary")
        self.install_ok.connect("clicked", lambda *_: self.run_install())
        buttons.append(self.install_ok)
        page.append(buttons)
        page.append(Gtk.Box(vexpand=True))
        self.installing = None
        return page

    def folder_field(self, box, title: str, hint: str, value: str, suggestions) -> Gtk.Entry:
        """A path field with the suggested folders as buttons under it."""
        entry = Gtk.Entry(text=value, hexpand=True, max_length=1024)
        self.guard_text_field(entry)
        entry.add_css_class("am-path")
        entry.connect("changed", lambda *_: self.update_install_check())
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        column.append(entry)
        if suggestions:
            chips = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=6, row_spacing=4,
                                column_spacing=4)
            for path in suggestions:
                chip = Gtk.Button(label=str(path).replace(str(Path.home()), "~", 1))
                chip.add_css_class("am-chip")
                chip.connect("clicked", lambda _b, p=str(path): entry.set_text(p))
                chips.append(chip)
            column.append(chips)
        self.setting_line(box, title, hint, column)
        return entry

    def open_install(self, rt, mode: str, *, repair=False):
        """mode: "install", "update", "models" (change the model folder) or "uninstall"."""
        inst = install_ctl.installer(rt.key)
        if inst is None or (mode in ("install", "update") and not inst.can_install):
            self.show_note(_("{0} cannot be installed from here yet.").format(rt.name))
            return
        if self.jobs.active(self.install_target(rt.key)):
            self.show_note(_("{0} is busy: see the top of the main page.").format(rt.name))
            return
        target = None
        if mode == "update" and type(inst).install is install_ctl.Installer.install:
            try:
                target = inst.maintenance_target()
            except (OSError, RuntimeError, ValueError) as error:
                self.show_note(str(error))
                return
        self.installing = {"rt": rt, "inst": inst, "mode": mode, "release": None, "gpu": None,
                           "target": target, "repair": repair,
                           "cancel": False, "busy": False, "from": self.view, "build": "",
                           "origin_page": guide_navigation.guide_origin(self)}
        self.install_build = None
        titles = {"install": _("Install {0}"), "update": _("Update {0}"), "models": _("Model folder of {0}"),
                  "uninstall": _("Uninstall {0}")}
        if repair:
            titles["update"] = _("Repair {0}")
        self.install_title.set_label(titles[mode].format(rt.name).upper())
        form = self.install_form
        while (child := form.get_first_child()) is not None:
            form.remove(child)
        self.install_bar.set_fraction(0)
        self.install_bar.set_visible(mode in ("install", "update"))
        self.install_status.set_label("")
        self.install_cancel.set_label(_("Cancel"))
        self.install_cancel.remove_css_class("am-danger")
        self.install_ok.remove_css_class("am-danger")
        self.install_ok.set_sensitive(True)
        self.install_ok.set_visible(True)
        self.install_folder = self.install_models = self.install_login = self.install_start = None
        runtimes = self.inventory.runtimes
        if mode == "install":
            self.install_intro.set_label(_("Looking for the latest version…"))
            folders = install_ctl.folder_suggestions(rt.key, runtimes)
            self.install_folder = self.folder_field(
                form, _("Program folder"), _("Where the program goes. Each version gets its own folder in it."),
                str(folders[0]), folders)
            if not inst.uses_models:
                pass                       # an agent: no model folder
            elif not llm_engine.of(rt).own_model_folder:
                # Its app's data folder holds its models, chats and settings; the app moves it later itself.
                models = [Path(os.path.expanduser(d)) for d in llm_engine.of(rt).data_folders(rt)[:1]] or [folders[0]]
                self.install_models = self.folder_field(
                    form, _("Data folder"), _("{0}'s models, chats and settings. Change it later in {0}.")
                    .format(rt.name), str(models[0]), models)
            else:
                models = install_ctl.models_suggestions(runtimes, folders[0], rt.key)
                self.install_models = self.folder_field(
                    form, _("Model folder"), _("Where the models go. You can change it later (right-click → Model folder…)."),
                    str(models[0]), models)
            self.add_build_choice(form, inst)
            if inst.has_service:
                self.install_login = Gtk.Switch(active=inst.login_default)
                self.setting_line(form, _("Start at login"), _("Start it with every login (its user service)."),
                                  self.install_login)
                self.install_start = Gtk.Switch(active=True)
                self.setting_line(form, _("Start now"), _("Start it as soon as it is installed."), self.install_start)
            self.install_ok.set_label(_("Install"))
            self.install_ok.set_sensitive(False)
            self.fetch_release()
        elif mode == "update":
            self.install_intro.set_label(_("Looking for the latest version…"))
            self.add_build_choice(form, inst)
            self.install_ok.set_label(_("Repair") if repair else _("Update"))
            self.install_ok.set_sensitive(False)
            self.fetch_release()
        elif mode == "models":
            current = inst.models_folder()
            self.install_intro.set_label(_("{0} looks for its models here. Models already in the old folder stay "
                                           "there; move them yourself if you want them in the new one.").format(rt.name))
            self.install_models = self.folder_field(form, _("Model folder"), "", current,
                                                    install_ctl.models_suggestions(runtimes, inst.installed_folder(), rt.key))
            self.install_ok.set_label(_("Change"))
        else:
            folder = inst.installed_folder()
            self.install_intro.set_label(
                _("Removes the program folder {0}, the command, the user service and its settings. "
                  "The models in {1} stay.").format(folder, inst.models_folder() or "—"))
            self.install_ok.set_label(_("Uninstall"))
            self.install_ok.add_css_class("am-danger")
        self.show_page("install")
        self.update_install_check()

    def add_build_choice(self, form, inst):
        """llama.cpp comes in builds per graphics interface; the one for this card is preselected."""
        self.install_build = None
        if not inst.builds:
            return
        gpu = install_ctl.detect_gpu()
        keys = [key for key, _label in inst.builds]
        current = self.installing.get("build") or inst.default_build(gpu)
        current = current if current in keys else keys[0]
        self.installing["build"] = current
        notes = {"vulkan": _("Vulkan: any AMD or NVIDIA card, nothing else needed."),
                 "rocm": _("ROCm: AMD, needs ROCm installed (/opt/rocm)."),
                 "cuda": _("CUDA: NVIDIA."), "cpu": _("CPU only: slow, for a test.")}
        self.settings_ready = False
        drop = self.dropdown([label for _key, label in inst.builds], keys.index(current),
                             lambda i: self.choose_build(keys[i]))
        self.setting_line(form, _("Build"), " ".join(notes[k] for k in keys), drop)
        self.settings_ready = True
        self.install_build = drop

    def choose_build(self, build: str):
        info = self.installing
        if info is None or info["busy"] or info.get("build") == build:
            return
        info["build"], info["release"] = build, None
        self.install_intro.set_label(_("Looking for the latest version…"))
        self.install_ok.set_sensitive(False)
        self.fetch_release()

    def fetch_release(self):
        info = self.installing

        def work():
            try:
                gpu = install_ctl.detect_gpu()
                release = info["inst"].latest(gpu, info.get("build", ""))
                error = None
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as problem:
                gpu = release = None
                error = str(problem)
            GLib.idle_add(done, gpu, release, error)

        def done(gpu, release, error):
            if self.installing is not info:
                return False
            if error:
                self.install_intro.set_label(_("Could not find a version to download: {0}").format(error))
                return False
            if info.get("build") and release is not None and not release.version.endswith(info["build"]):
                return False               # an answer for a build chosen before
            info["gpu"], info["release"] = gpu, release
            if gpu.vendor == "cpu":
                card = _("no graphics card found: the processor")
            elif info["inst"].builds:
                # The chosen build names the interface (Vulkan, ROCm, CUDA, CPU).
                label = dict(info["inst"].builds).get(info.get("build"), "")
                card = f"{short_gpu(gpu.name, gpu.vram)} ({label})" if label else short_gpu(gpu.name, gpu.vram)
            elif llm_engine.of(info["rt"]).gpu_build(gpu.vendor):
                card = f"{short_gpu(gpu.name, gpu.vram)} ({llm_engine.of(info['rt']).gpu_build(gpu.vendor)})"
            else:
                card = short_gpu(gpu.name, gpu.vram)
            current = info["inst"].current_version()
            if info["mode"] == "update" and not info.get("repair") and current == release.version:
                self.install_intro.set_label(_("{0} is up to date ({1}).").format(info["rt"].name, current))
                self.install_ok.set_visible(False)
                return False
            if info.get("repair") and info["rt"].key in install_ctl.AGENT_INSTALLERS and current != release.version:
                self.install_intro.set_label(_("This version is unavailable. Use Update or the original installer."))
                self.install_ok.set_visible(False)
                return False
            download = size_text(release.size) if release.size else _("several GB, through pip")
            self.install_intro.set_label(
                (_("Version {0} ({1} download) for {2}. Installed in your own folder: no password needed.")
                 if info["mode"] == "install" else _("{3} → {0} ({1} download) for {2}. The settings and models stay."))
                .format(release.version, download, card, current) +
                ("\n" + info["target"][0] if info.get("target") else ""))
            self.update_install_check()
            return False

        threading.Thread(target=work, daemon=True).start()

    def update_install_check(self):
        """Folder checks and free space, as the folders are typed."""
        info = self.installing
        if info is None or info["busy"]:
            return
        problems = []
        for entry in (self.install_folder, self.install_models):
            if entry is None:
                continue
            try:
                install_ctl.check_folder(entry.get_text())
                entry.remove_css_class("error")
            except ValueError as error:
                entry.add_css_class("error")
                problems.append(str(error))
        release = info.get("release")
        if release is not None and self.install_folder is not None and not problems:
            free = install_ctl.free_bytes(install_ctl.check_folder(self.install_folder.get_text()))
            needed = release.size * 3 if release.size else 15 * 10**9   # archives and what they unpack to; vLLM: pip
            if free < needed:
                problems.append(_("not enough space: {0} free, about {1} needed").format(size_text(free),
                                                                                         size_text(needed)))
        self.install_status.set_label(" · ".join(problems))
        ready = not problems and (info["mode"] in ("models", "uninstall") or release is not None)
        self.install_ok.set_sensitive(ready)

    @staticmethod
    def install_target(key: str) -> str:
        return f"agent:{key}" if key in install_ctl.AGENT_INSTALLERS else f"runtime:{key}"

    def run_install(self):
        info = self.installing
        if info is None or info["busy"]:
            return
        inst, mode = info["inst"], info["mode"]
        try:
            folder = install_ctl.check_folder(self.install_folder.get_text()) if self.install_folder else None
            models = install_ctl.check_folder(self.install_models.get_text()) if self.install_models else None
        except ValueError as error:
            self.install_status.set_label(str(error))
            return
        params = {"key": inst.key, "name": info["rt"].name, "mode": mode,
                  "target": info.get("target"),
                  "folder": str(folder) if folder else "", "models": str(models) if models else "",
                  "login": self.install_login.get_active() if self.install_login else False,
                  "start_now": self.install_start.get_active() if self.install_start else False,
                  "build": info.get("build", ""),
                  "release": info["release"].to_json() if info.get("release") is not None else None}
        job = self.start_install_job(params)
        if job is None:
            return
        info["busy"], info["job"] = True, job.id
        self.install_ok.set_sensitive(False)
        for widget in (self.install_folder, self.install_models, self.install_login, self.install_start,
                       getattr(self, "install_build", None)):
            if widget is not None:
                widget.set_sensitive(False)
        self.install_cancel.set_label(_("Stop"))
        self.install_cancel.add_css_class("am-danger")

    def start_install_job(self, params: dict, replaces: str = ""):
        """Install, update, model folder or uninstall as a background job. An install or
        update is kept by jobs.py (its release with the checksums) to continue after an
        interruption; the files it already downloaded and checked are not fetched again."""
        inst = install_ctl.installer(str(params.get("key")))
        mode = params.get("mode")
        try:
            if inst is None or mode not in ("install", "update", "models", "uninstall"):
                raise ValueError(_("this install cannot be continued"))
            release = install_ctl.Release.from_json(params["release"]) if params.get("release") else None
            if mode in ("install", "update") and (release is None or not inst.can_install):
                raise ValueError(_("this install cannot be continued"))
            build = str(params.get("build") or "")
            if build and build not in dict(inst.builds):
                raise ValueError(_("this install cannot be continued"))
            folder = install_ctl.check_folder(params["folder"]) if params.get("folder") else None
            models = install_ctl.check_folder(params["models"]) if params.get("models") else None
            if mode == "update" and type(inst).install is install_ctl.Installer.install:
                if params.get("target") != inst.maintenance_target():
                    raise ValueError("The installation changed. Review it again.")
            if mode == "install" and folder is None:
                raise ValueError(_("this install cannot be continued"))
        except (ValueError, TypeError, KeyError, IndexError, OSError, RuntimeError) as error:
            self.show_note(_("Not done: {0}").format(error))
            if replaces:
                self.jobs.discard(replaces)
                self.render_jobs()
            return None
        if mode == "update" and not self.rule_allows("update",
                "agents" if inst.key in install_ctl.AGENT_INSTALLERS else "providers", inst.key):
            return None
        name = str(params.get("name") or inst.name)[:80]
        login, start_now = bool(params.get("login")), bool(params.get("start_now"))

        def work(progress, cancelled):
            nonlocal release
            gpu = install_ctl.detect_gpu()
            if replaces and release is not None:
                # Continued from jobs.json: the assets and checksums come from the release again,
                # not from the file (it only names the version that was being installed).
                fresh = inst.latest(gpu, build)
                if fresh.version != release.version:
                    raise ValueError(_("{0} {1} is out now: start the update again").format(inst.name, fresh.version))
                release = fresh
            if mode == "install":
                inst.install(folder, models, login, start_now, gpu, release, progress, cancelled)
            elif mode == "update":
                inst.update(release, gpu, progress, cancelled, reviewed=params.get("target"))
            elif mode == "models":
                inst.set_models_folder(models)
            else:
                inst.uninstall()

        titles = {"install": _("Installing {0}"), "update": _("Updating {0}"),
                  "models": _("Moving the model folder of {0}"), "uninstall": _("Uninstalling {0}")}
        spec = dict(params, kind="install") if mode in ("install", "update") else None
        return self.jobs.start("install", titles[mode].format(name), work, spec, self.install_target(inst.key),
                               on_end=lambda job: GLib.idle_add(self.install_job_ended, job, mode, name),
                               replaces=replaces)

    def install_job_ended(self, job, mode: str, name: str):
        info = self.installing
        here = info is not None and info.get("job") == job.id
        if here:
            info["busy"] = False
            self.install_cancel.set_label(_("Cancel"))
            self.install_cancel.remove_css_class("am-danger")
        if job.state == "done":
            messages = {"install": _("{0} installed"), "update": _("{0} updated"),
                        "models": _("{0}: model folder changed"), "uninstall": _("{0} uninstalled")}
            if here:
                self.close_install(navigate=self.page_name() == "install")
            self.collect()
            self.refresh_overview()
            self.refresh_map()
            self.show_note(messages[mode].format(name))
            GLib.timeout_add_seconds(10, self.dismiss_done_job, job.id)
            self.run_health()
        else:
            error = job.error if job.state == "failed" else _("cancelled")
            if here:
                self.install_status.set_label(_("Not done: {0}").format(error))
                self.install_ok.set_sensitive(True)
                for widget in (self.install_folder, self.install_models, self.install_login, self.install_start):
                    if widget is not None:
                        widget.set_sensitive(True)
            elif job.state == "failed":
                self.show_note(_("Not done: {0}").format(error))
        self.render_jobs()
        return False

    def cancel_install(self):
        info = self.installing
        if info is not None and info["busy"] and info.get("job"):
            self.jobs.stop(info["job"])      # the download stops; the page stays to show it
            return
        self.close_install()

    def close_install(self, navigate=True):
        """Back: a running install goes on in the background (the main page shows it)."""
        info = self.installing
        self.installing = None
        if not navigate:
            guide_navigation.defer_return(self, "install", info)
            return
        if guide_navigation.resume_guide(self, info):
            return
        self.show_view(info["from"] if info else self.view, save=False)

    # --- right-click menus of a local LLM and an agent ---------------------------------------------------

    def runtime_menu(self, rt, popover) -> tuple[str, list]:
        """A local LLM: install, update, models, start, stop, free GPU memory, start at login."""
        state = {"running": _("running"), "noserver": _("open, server off"), "stopped": _("installed, not running")}.get(graph.runtime_status(rt),
                                                                                       _("not installed"))
        items = []
        inst = install_ctl.installer(rt.key)
        ours = inst is not None and inst.installed_folder() is not None
        actions = []
        if not rt.installed and inst is not None and inst.can_install:
            actions.append((_("Install…"), "install"))
        elif ours:
            actions += ([(_("Update…"), "update")] if inst.can_install else []) \
                + ([(_("Model folder…"), "models")] if llm_engine.of(rt).own_model_folder else []) \
                + [(_("Uninstall…"), "uninstall")]
        if rt.installed and llm_engine.of(rt).models_page:
            actions.insert(0, (_("Models…"), "download"))
        if inst is not None and not inst.can_install and (ours or not rt.installed):
            items.append(self.menu_note(_("{0} publishes no checksum for its download, so AI Agents Map does not "
                                          "install or update it. Get it from {1}.").format(rt.name, inst.site)))
        for label, mode in actions:
            items.append(self.menu_item(label, popover, lambda m=mode: self.open_models(rt) if m == "download"
                                        else self.open_install(rt, m)))
        if not actions and rt.installed and inst is not None:
            items.append(self.menu_note(_("Installed by hand: AI Agents Map does not update or remove it.")))
        if rt.installed and llm_engine.of(rt).config:
            items.append(self.menu_item(_("Setup"), popover, lambda: self.open_provider_config(rt),
                                        _("Configure this local provider for this PC")))
        adapter = providers.get(rt.key)
        if not actions and adapter is not None and adapter.install and \
                install_recipes.choose(adapter.install, "uninstall" if rt.installed else "install",
                                       "package" if rt.installed else "") is not None:
            # Not one of the app's own installs: its recipe (a package command, a web page).
            items.append(self.menu_item(_("Uninstall…") if rt.installed else _("Install…"), popover,
                                        lambda: self.offer_install("runtime", rt.key,
                                                                   "uninstall" if rt.installed else "install")))
            if rt.installed and install_recipes.choose(adapter.install, "update", "package") is not None:
                items.append(self.menu_item(_("Update…"), popover, lambda: self.offer_install("runtime", rt.key, "update")))
        if not runtime_ctl.can_control(rt):
            if rt.installed or inst is None:
                items.append(self.menu_note(_("Not installed.") if not rt.installed else
                                            _("No user service starts it, so it cannot be started from here.")))
            return f"{rt.name} · {state}", items
        if rt.running and self.runtime_users(rt.key):
            items.insert(0, self.menu_note(_("In use by {0}").format(self.runtime_users(rt.key))))
        if rt.server_off:
            items.append(self.menu_item(_("Start server"), popover,
                                        lambda: self.control_runtime(rt, runtime_ctl.start, _("Start server")),
                                        _("The app is open, but agents reach it only through its server (lms server start).")))
        elif rt.running:
            items.append(self.menu_item(_("Stop"), popover, lambda: self.control_runtime(rt, runtime_ctl.stop, _("Stop"))))
            items.append(self.menu_item(_("Free GPU memory"), popover,
                                        lambda: self.control_runtime(rt, runtime_ctl.unload, _("Free GPU memory")),
                                        _("Unloads its models; it keeps running and loads one again when asked.")))
        else:
            items.append(self.menu_item(_("Start"), popover,
                                        lambda: self.control_runtime(rt, runtime_ctl.start, _("Start"))))
        login = runtime_ctl.start_at_login(rt)
        if login is not None:
            check = Gtk.CheckButton(label=_("Start at login"), active=login)
            check.add_css_class("am-menu-check")
            check.set_tooltip_text(_("Enables or disables the user service {0}.").format(rt.service))
            check.connect("toggled", lambda b: self.control_runtime(
                rt, lambda r: runtime_ctl.set_start_at_login(r, b.get_active()), _("Start at login")))
            items.append(check)
        return f"{rt.name} · {state}", items

    def install_agent_menu(self, agent, popover) -> tuple[str, list]:
        """An agent AI Agents Map installs itself (DeepSeek Harness, LM Studio Bionic)."""
        import types
        inst = install_ctl.AGENT_INSTALLERS[agent.command]
        ours = inst.installed_folder() is not None
        target = types.SimpleNamespace(key=agent.command, name=agent.name, installed=agent.installed)
        title = f"{agent.name} · " + (agent.version or _("installed") if agent.installed else _("not installed"))
        items = []
        update = [(_("Update…"), "update")] if inst.can_install else []
        actions = update + [(_("Uninstall…"), "uninstall")] if ours else \
            [] if agent.installed or not inst.can_install else [(_("Install…"), "install")]
        if not inst.can_install:
            items.append(self.menu_note(_("{0} publishes no checksum for its download, so AI Agents Map does not "
                                          "install or update it. Get it from {1}.").format(agent.name, inst.site)))
        elif agent.installed and not ours:
            items.append(self.menu_note(_("Installed by hand: update it the way you installed it.")))
        for label, mode in actions:
            items.append(self.menu_item(label, popover, lambda m=mode: self.open_install(target, m)))
        return title, items

    def research_menu(self, agent, popover) -> list:
        """A new agent: what the web look-up found, and Look up again."""
        _label, value, _tip = self.research_row(agent)
        label = _("Look up again on the web") if agent_profiles.load(agent.command) else _("Look up on the web…")
        found = ai_helper.in_order({a.command for a in self.agent_list if a.installed})
        who = " / ".join(ai_helper.name_of(c) for c in found) if found else _("Claude Code or Codex")
        return [self.menu_note(value),
                self.menu_note(_("Sent to {0}; uses its tokens.").format(who) + " "
                               + ai_helper.forwarding_warning(who)),
                self.menu_item(label, popover, lambda: self.start_research(agent),
                               enabled=agent.command not in self.researching)]

    def ask_stop_runtime(self, key: str):
        """The stop button of a local LLM holding GPU memory: stop it, or only unload its models."""
        if not self.rule_allows("stop", "providers", key):
            return
        rt = next((r for r in self.inventory.runtimes if r.key == key), None)
        if rt is None:
            return
        users = self.runtime_users(rt.key)
        lms = llm_engine.of(rt).app_without_server
        body = _("{0}: {1}").format(_("Free GPU memory"),
                                    _("Unloads its models; it keeps running and loads one again when asked."))
        if runtime_ctl.can_control(rt):
            body += " " + (_("Stop server ends its server; the app stays open with its models loaded.") if lms
                           else _("Stop ends it; agents using it cannot reach it until it is started again."))
        if users:
            body += "\n\n" + _("In use by {0}").format(users)
        dialog = Adw.AlertDialog(heading=_("Stop {0}?").format(rt.name), body=body)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("free", _("Free GPU memory"))
        if runtime_ctl.can_control(rt):
            dialog.add_response("stop", _("Stop server") if lms else _("Stop"))
            dialog.set_response_appearance("stop", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("free")
        dialog.set_close_response("cancel")

        def answered(_dialog, response):
            if response == "free":
                self.control_runtime(rt, runtime_ctl.unload, _("Free GPU memory"))
            elif response == "stop":
                self.control_runtime(rt, runtime_ctl.stop, _("Stop server") if lms else _("Stop"))
        dialog.connect("response", answered)
        dialog.present(self.window)

    def control_runtime(self, rt, action, label: str):
        """Run a start/stop on a thread; look again once it has had a moment."""
        stops = getattr(action, "__name__", "") in ("stop", "unload")     # stop it, or free its GPU memory
        if not self.rule_allows("stop" if stops else "start", "providers", rt.key):
            return
        self.show_note(_("{0}: {1}…").format(rt.name, label))

        def work():
            ok, message = action(rt)
            GLib.timeout_add(1500, lambda: done(ok, message))

        def done(ok, message):
            self.collect()
            self.refresh_overview()
            self.refresh_map()
            status = {"running": _("running"), "noserver": _("open, server off"), "stopped": _("installed, not running")}.get(
                graph.runtime_status(next(r for r in self.inventory.runtimes if r.key == rt.key)), "")
            self.show_note(_("{0}: {1}").format(rt.name, status) if ok else
                           _("{0}: {1} failed ({2})").format(rt.name, label, message))
            return False

        threading.Thread(target=work, daemon=True).start()

    # --- right-click on a box ---------------------------------------------------------------

    # --- right-click menus on the map ---------------------------------------------------------

    def context_popover(self, view, rect) -> Gtk.Popover:
        """An empty right-click menu below the box (framed: popover.am-menu)."""
        popover = Gtk.Popover()
        popover.add_css_class("am-menu")
        popover.set_parent(view)
        area = Gdk.Rectangle()
        area.x, area.y, area.width, area.height = (int(v) for v in rect)
        popover.set_pointing_to(area)
        popover.set_position(Gtk.PositionType.BOTTOM)
        popover.connect("closed", lambda p: GLib.idle_add(p.unparent))
        return popover

    def show_menu(self, popover, title: str, groups):
        """The box's name, then its groups of entries with a line between groups; empty
        groups are left out, and a menu with no entries at all is not shown."""
        groups = [g for g in groups if g]
        if not groups:
            popover.unparent()
            return
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        label = Gtk.Label(label=title, xalign=0)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_max_width_chars(36)
        label.add_css_class("am-agent-name")
        label.add_css_class("am-menu-title")
        box.append(label)
        for group in groups:
            rule = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
            rule.add_css_class("am-menu-rule")
            box.append(rule)
            for widget in group:
                box.append(widget)
        popover.set_child(box)
        popover.popup()

    def menu_item(self, label: str, popover, action, tip: str = "", enabled: bool = True) -> Gtk.Widget:
        """One entry: the full width of the menu, its text on the left, as every other entry."""
        item = Gtk.Button()
        text = Gtk.Label(label=label, xalign=0)
        item.set_child(text)
        item.add_css_class("flat")
        item.add_css_class("am-menu-item")
        if tip:
            item.set_tooltip_text(tip)
        item.set_sensitive(enabled)
        item.connect("clicked", lambda *_: (popover.popdown(), action()))
        return item

    @staticmethod
    def menu_note(text: str) -> Gtk.Widget:
        note = Gtk.Label(label=text, xalign=0, wrap=True, max_width_chars=36)
        note.add_css_class("am-agent-detail")
        note.add_css_class("am-menu-note")
        return note

    def map_start_state(self, node_id: str) -> str:
        """An agent box's start button: "show" while it runs here, "outside" while exactly one
        instance runs elsewhere (a terminal window of its own), "start" when it can be started,
        else "" (no button)."""
        kind, _sep, ident = node_id.partition(":")
        if kind != "agent":
            return ""
        agent = next((a for a in self.agent_list if a.command == ident), None)
        if agent is None or not agent.installed or not terminal_pane.program(agent.command):
            return ""
        pane = self.sessions.get(agent.command)
        if pane is not None and pane.running:
            return "show"
        return "outside" if getattr(self, "agent_outside", {}).get(agent.command) else "start"

    def outside_instances(self, pids: dict) -> dict:
        """{agent: [process ids]} of the instances not running in a terminal here (/proc only)."""
        embedded = {c: p.pid for c, p in list(getattr(self, "sessions", {}).items()) if p.running and p.pid}
        found = {}
        for command, ids in pids.items():
            here = embedded.get(command)
            outside = [pid for pid in ids if not here or (pid != here and here not in agent_terminals.ancestors(pid))]
            if outside:
                found[command] = outside
        return found

    def show_terminals(self, command: str, rect=None):
        """The console on an agent's box: its terminal here, its terminal windows, its background
        instances (watched in a new terminal). One of them: shown at once; several: a menu."""
        agent = next((a for a in self.agent_list if a.command == command), None)
        if agent is None:
            return
        pane = self.sessions.get(command)
        embedded = pane.pid if pane is not None and pane.running else None
        outside = list(getattr(self, "agent_pids", {}).get(command, ()))
        every = [pid for ids in getattr(self, "agent_pids", {}).values() for pid in ids]

        def work():
            try:
                targets = desktop.terminal_windows()
            except Exception:
                targets = {}
            windows = {pid: title for pid, (title, address) in targets.items()}
            found = agent_terminals.instances(outside, windows, embedded, every)
            for item in found:
                if item.kind == "window":
                    item.address = targets[item.window][1]
            GLib.idle_add(done, found)

        def done(found):
            choices = ([("here", (pane, embedded))] if embedded else []) + [
                (i.kind, i) for i in found if i.started and (i.kind != "window" or i.address)]
            if not choices:
                self.toast(_("Its terminal window was not found."), 4)
            elif len(choices) == 1 and len(found) <= 1 and choices[0][0] != "background":
                self.open_terminal_choice(agent, *choices[0])
            else:
                # The agent may be filtered out or on a different tab.
                box = self.side_map.boxes.get(f"agent:{command}") if self.side_map.get_mapped() else None
                if box is None:
                    popover = self.context_popover(self.header_more, (0, 0, 1, 1))
                else:
                    area = rect or self.side_map.to_pixels(box)
                    popover = self.context_popover(self.side_map, area)
                items = []
                for kind, instance in choices:
                    label, tip = self.terminal_choice_text(kind, instance)
                    items.append(self.menu_item(label, popover, lambda k=kind, i=instance:
                                                self.open_terminal_choice(agent, k, i), tip))
                self.show_menu(popover, _("Terminals of {0}").format(agent.name), [items])
            return False

        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def terminal_choice_text(kind: str, instance) -> tuple[str, str]:
        """(label, tip) of one entry in the console's menu."""
        if kind == "here":
            return _("Here, in this window"), _("The terminal in AI Agents Map's own window")
        where = inventory.tilde(instance.cwd) if instance.cwd else ""
        tip = _("Started {0} in {1}").format(agent_terminals.when(instance.started), where) if where else ""
        if kind == "window":
            title = " ".join(instance.title.split())[:48] or where
            return _("Terminal window · {0}").format(title), tip
        return _("In the background · {0} · watch it in a new terminal").format(where or str(instance.pid)), tip

    def open_terminal_choice(self, agent, kind: str, instance):
        if kind == "here":
            pane, pid = instance
            if self.sessions.get(agent.command) is pane and pane.running and pane.pid == pid:
                self.show_terminal(agent.command)
            else:
                self.toast(_("Its terminal window was not found."), 4)
            return

        def work():
            try:
                current = {}
                provider_watch.agent_instances([agent.command], pids=current)
                if (instance.pid not in current.get(agent.command, ()) or not instance.started
                        or not agent_terminals.alive(instance.pid, instance.started)):
                    shown = False
                elif kind == "window":
                    shown = desktop.focus_terminal(instance)
                else:                 # a background instance: what it writes, followed in a new terminal
                    harness = harnesses.get(agent.command)
                    form = harness.session_files if harness is not None and harness.session_files else "-"
                    shown = desktop.run_in_terminal([sys.executable, str(Path(__file__).resolve().parent / "session_follow.py"),
                                                     form, str(instance.pid), agent.name])
            except Exception:
                shown = False
            GLib.idle_add(done, shown)

        def done(shown):
            if not shown:
                self.toast(_("Its terminal window was not found.") if kind == "window"
                           else _("No terminal could be opened."), 4)
            return False

        threading.Thread(target=work, daemon=True).start()

    def map_start(self, node_id: str):
        """The start button on an agent's box: start it here (its stop and console are their own buttons)."""
        state = self.map_start_state(node_id)
        ident = node_id.partition(":")[2]
        if state in ("start", "outside"):        # outside: another one here (its console is beside it)
            agent = next(a for a in self.agent_list if a.command == ident)
            self.start_agent(agent, None, "here")

    def map_console(self, node_id: str, rect=None):
        """The console on a running agent's box (rect: where it is, for the menu)."""
        if self.map_start_state(node_id) in ("show", "outside"):
            self.show_terminals(node_id.partition(":")[2], rect)

    def map_halt(self, node_id: str, rect=None):
        """The stop button left of an agent's start button: a menu of its instances outside this
        window (terminal windows, background: e.g. a `pi -p` another program started, which closing
        a terminal does not end); the one picked is stopped. The menu is the confirmation."""
        if not self.rule_allows("stop", "agents", node_id.partition(":")[2]):
            return
        command = node_id.partition(":")[2]
        agent = next((a for a in self.agent_list if a.command == command), None)
        outside = list(getattr(self, "agent_outside", {}).get(command) or ())
        if agent is None or not outside:
            return
        every = [pid for ids in getattr(self, "agent_pids", {}).values() for pid in ids]

        def work():
            try:
                windows = desktop.windows()
            except Exception:
                windows = {}
            GLib.idle_add(done, agent_terminals.instances(outside, windows, None, every))

        def done(found):
            if not found:
                self.toast(_("It does not run outside this window any more."), 4)
                return False
            area = rect or self.side_map.to_pixels(self.side_map.boxes[node_id])
            popover = self.context_popover(self.side_map, area)
            items = []
            for instance in found:
                label, tip = self.stop_choice_text(instance)
                items.append(self.menu_item(label, popover, lambda i=instance: self.halt_instance(agent, i), tip))
            self.show_menu(popover, _("Stop which {0}?").format(agent.name), [items])
            return False

        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def stop_choice_text(instance) -> tuple[str, str]:
        """(label, tip) of one entry in the stop button's menu."""
        where = inventory.tilde(instance.cwd) if instance.cwd else ""
        tip = _("Started {0} in {1}").format(agent_terminals.when(instance.started), where) if where else ""
        if instance.kind == "window":
            title = " ".join(instance.title.split())[:48] or where
            return _("Terminal window · {0}").format(title), tip
        return _("In the background · {0}").format(where or str(instance.pid)), tip

    def halt_instance(self, agent, instance):
        """End that one instance (agent_terminals.stop), then show it gone."""
        def work():
            try:
                gone = agent_terminals.stop(instance.pid, instance.started)
            except Exception:
                gone = False
            GLib.idle_add(done, gone)

        def done(gone):
            if gone:
                left = [p for p in getattr(self, "agent_outside", {}).get(agent.command) or () if p != instance.pid]
                if left:
                    self.agent_outside[agent.command] = left
                else:
                    self.agent_outside.pop(agent.command, None)
                self.side_map.queue_draw()
            self.toast(_("{0} stopped").format(agent.name) if gone
                       else _("{0} could not be stopped").format(agent.name), 4)
            return False

        threading.Thread(target=work, daemon=True).start()

    def card_actions(self, node_id: str, popover) -> tuple[list, list]:
        """The buttons of a box's card, as menu entries: (start entries, Details entries).
        An agent: Start here / Start in terminal (Show terminal / Stop while it runs here),
        Details. A local LLM, MCP server or skill folder: Details; an MCP server also Remove."""
        kind, _sep, ident = node_id.partition(":")
        starts, details = [], []
        if kind == "agent":
            agent = next((a for a in self.agent_list if a.command == ident), None)
            if agent is None or not agent.installed:
                return starts, details
            if terminal_pane.program(agent.command):
                pane = self.sessions.get(agent.command)
                if getattr(self, "agent_outside", {}).get(ident):
                    starts.append(self.menu_item(_("Terminals…"), popover, lambda: self.show_terminals(ident),
                                                 _("Its terminal windows, and what runs in the background "
                                                   "(watched in a new terminal)")))
                    starts.append(self.menu_item(_("Stop…"), popover, lambda: self.map_halt(node_id),
                                                 _("Stop one of its instances outside this window (terminal "
                                                   "windows, background)…")))
                if pane is not None and pane.running:
                    starts.append(self.menu_item(_("Show terminal"), popover, lambda: self.show_terminal(ident),
                                                 _("Show the terminal {0} runs in here").format(agent.name)))
                    starts.append(self.menu_item(_("Stop"), popover, lambda: self.confirm_stop_agent(ident),
                                                 _("End {0} and what it started (its MCP servers)").format(agent.name)))
                else:
                    starts.append(self.menu_item(_("Start here"), popover,
                                                 lambda: self.start_agent(agent, None, "here"),
                                                 _("Start {0} in {1}, in a terminal in this window; Stop ends it")
                                                 .format(agent.name, self.agent_folder())))
                    starts.append(self.menu_item(_("Start in terminal"), popover,
                                                 lambda: self.start_agent(agent, None, "terminal"),
                                                 _("Start {0} in {1}, in a terminal window of its own")
                                                 .format(agent.name, self.agent_folder())))
            # What it is doing now (task 074), the projects it is in (task 091).
            details.append(self.menu_item(_("What is it doing?"), popover, lambda: self.open_agent_activity(ident),
                                          _("What {0} is working on now, from its session files").format(agent.name)))
            projects = main_tabs.used_in(getattr(self, "project_summary", None)).get(ident, 0)
            if projects:
                details.append(self.menu_item(main_tabs.used_in_text(projects), popover,
                                              lambda: self.projects_for_agent(ident)))
            details.append(self.menu_item(_("Details"), popover, lambda: self.open_agent_status(agent)))
        elif kind == "runtime":
            details.append(self.menu_item(_("Details"), popover, lambda: self.open_runtime_status(ident)))
        elif kind == "mcp" and self.details_opener(node_id):
            details.append(self.menu_item(_("Details"), popover, self.details_opener(node_id)))
            server = next(s for s in self.inventory.mcp if s.id == ident)
            details.insert(0, self.menu_item(_("Manage access"), popover,
                                             self.server_action(server, lambda: self.manage_access(node_id))))
            details.append(self.menu_item(_("Remove"), popover, self.server_action(server, lambda: self.open_mcp_delete(ident)),
                                          _("Take it from every agent and from the list")))
        elif kind == "skills" and any(s.path == ident for s in self.inventory.skill_sets):
            details.append(self.menu_item(_("Details"), popover, lambda: self.open_skills_details(ident)))
            details.insert(0, self.menu_item(_("Manage access"), popover, lambda: self.manage_access(node_id)))
        return starts, details

    def map_missing(self, built) -> dict:
        """{card key: [(kind, command, name, add-on id)]}: Maprisma's _missingPrograms. An agent add-on
        switched on whose agent is not installed; a local LLM add-on that installs its program
        (capability installer) whose LLM is not on the map."""
        on_map = {n.id for n in built.nodes}
        found, seen = {}, set()
        for addon in getattr(self, "addons", []):
            if addon.state != "loaded":
                continue
            for name in addon.provides:
                if addon.kind == "agent":
                    # The agent list holds what is on this PC; the add-on's facts name the others.
                    agent = next((a for a in self.agent_list if a.command == name), None)
                    harness = harnesses.get(name)
                    if (agent is not None and agent.installed) or harness is None \
                            or f"agent:{name}" in on_map or name in seen:
                        continue
                    key = "agents-local" if harness.local_llm else "agents"
                    found.setdefault(key, []).append(("agent", name, harness.name, addon.id))
                    seen.add(name)
                elif addon.kind == "provider" and "installer" in addon.capabilities \
                        and f"runtime:{name}" not in on_map and f"runtime:{name}" not in seen:
                    found.setdefault("local", []).append(("runtime", name, addon.name, addon.id))
                    seen.add(f"runtime:{name}")
        return found

    def missing_menu(self, item, rect):
        """A program switched on but not installed: Install…, its Add-on…, Switch off (Maprisma's
        MapMissingCard)."""
        kind, command, name, addon_id = item
        popover = self.context_popover(self.side_map, rect)

        def switch_off():
            if not self.addon_rule_allows("off", addon_id):
                return
            addon_store.set_enabled(addon_id, False)
            self.reload_addons()
        self.show_menu(popover, name, [[
            self.menu_item(_("Install…"), popover, lambda: self.offer_install(kind, command, "install")),
            self.menu_item(_("Add-on…"), popover, lambda: self.open_addons(addon_id)),
            self.menu_item(_("Switch off"), popover, switch_off,
                           _("Its add-on is switched off: it is no longer offered on the map")),
        ]])

    def map_add(self, kind: str, target: str):
        """A card's + card: Add MCP server, Add skills, or a local LLM's models to download."""
        if kind == "mcp":
            self.open_add_mcp()
        elif kind == "skills":
            self.open_add_skills()
        elif kind == "model":
            if not target:
                selected_rt = next((nid.partition(":")[2] for nid in getattr(self, "selection", ())
                                    if nid.startswith("runtime:")), "")
                target = selected_rt
            rt = next((r for r in self.inventory.runtimes if r.key == target), None)
            if rt is None and not target:
                rt = next((r for r in self.inventory.runtimes
                           if r.installed and llm_engine.of(r).models_page), None)
            if rt is not None:
                self.open_models(rt)

    def details_opener(self, node_id: str):
        """What a box's ⓘ opens (the same as Details in its menu), or None for a box without details."""
        kind, _sep, ident = node_id.partition(":")
        if kind == "agent":
            agent = next((a for a in self.agent_list if a.command == ident and a.installed), None)
            return (lambda: self.open_agent_status(agent)) if agent is not None else None
        if kind == "runtime":
            return lambda: self.open_runtime_status(ident)
        if kind == "mcp":
            server = next((m for m in self.inventory.mcp if m.id == ident), None)
            if server:
                return self.server_details_action(server)
        if kind == "skills" and any(s.path == ident for s in self.inventory.skill_sets):
            return lambda: self.open_skills_details(ident)
        return None

    def show_context(self, view, node_id: str, rect, extra=()):
        """A box's right-click menu: what only it has (a local LLM's install, start and stop, an
        agent's install or web look-up), an update when there is one, its card's actions, then
        Details and what removes it, each group set off by a line. Setup's cards use it too."""
        kind, _sep, ident = node_id.partition(":")
        title, own = self.item_name(node_id), []
        popover = self.context_popover(view, rect)
        if kind == "runtime":
            rt = next((r for r in self.inventory.runtimes if r.key == ident), None)
            if rt is None:
                popover.unparent()
                return
            title, own = self.runtime_menu(rt, popover)
        elif kind == "agent":
            agent = next((a for a in self.agent_list if a.command == ident), None)
            if agent is None:
                popover.unparent()
                return
            if agent.command in install_ctl.AGENT_INSTALLERS:
                title, own = self.install_agent_menu(agent, popover)
            else:
                if agent.installed and self.is_new_agent(agent.command):
                    own = self.research_menu(agent, popover)
                adapter = harnesses.get(agent.command)
                if adapter is not None and adapter.install:
                    action = "uninstall" if agent.installed else "install"
                    # Uninstall only where a way to remove it is known (not for a system package).
                    if not agent.installed or install_recipes.choose(adapter.install, "uninstall",
                                                                     agent.source) is not None:
                        own = list(own) + [self.menu_item(_("Uninstall…") if agent.installed else _("Install…"),
                                                          popover, lambda a=action: self.offer_install("agent", ident, a))]
                    # How it is updated comes from the same ways (mise, npm, pipx, uv, its own updater).
                    if agent.installed and install_recipes.choose(adapter.install, "update", agent.source) is not None:
                        own = list(own) + [self.menu_item(_("Update…"), popover,
                                                          lambda: self.offer_install("agent", ident, "update"))]
            if agent.installed and self.sign_in_access(agent.command) is not None:
                own = list(own) + [self.menu_item(_("Sign in…"), popover, lambda: self.offer_sign_in(ident),
                                                  _("Subscription, account or API key"))]
        if kind in ("agent", "runtime"):
            configure = self.configure_menu_item(kind, ident, popover)
            if configure is not None:
                own = list(own) + [configure]
        danger = []
        if kind == "model":
            own, danger = self.model_menu(view, rect, node_id, popover)
        newer = self.update_menu_items(node_id, popover)
        starts, details = self.card_actions(node_id, popover)
        if kind in ("agent", "runtime", "model", "cloud", "mcp") and view is self.side_map:
            # Ask AI about this box (Maprisma's map menu): the question filled in, nothing sent yet.
            label = self.item_name(node_id)
            details = list(details) + [self.menu_item(_("Ask AI"), popover, lambda: self.to_map_first(
                lambda: self.open_ask_ai(prompt=_("Tell me about {0}").format(label))))]
        self.show_menu(popover, title, [newer, own, starts, details, [e(popover) for e in extra], danger])

    # --- size ----------------------------------------------------------------------

    def launcher_entry_on_open(self):
        """The launcher entry is opt-in: asked once, then kept as the setting says
        (only on a desktop where the app offers its own entry)."""
        if not desktop.launcher_entry():
            return
        wanted = ai_core.setting("launcher_entry")
        if isinstance(wanted, bool):
            app_entry.ensure_entry(wanted)
            return

        def answer(on: bool):
            self.save_setting(launcher_entry=on)
            app_entry.ensure_entry(on)
            if not on:
                self.show_notice(_("You can add it later in Settings › Omarchy app."))
        GLib.timeout_add(1500, lambda: self.show_offer(
            _("Add AI Agents Map to Omarchy's app launcher (Super + Space)?"), _("Add"), _("Not now"),
            lambda: answer(True), lambda: answer(False)) or False)

    MAP_NARROW = 700     # below it the first connection's three steps stand one under the other

    def narrow_map_page(self):
        """The map page in a narrow window: the first connection's steps, and the empty map's buttons, one
        under the other."""
        if getattr(self, "window", None) is None:
            return
        width = self.real_width() or self.window.get_width()
        narrow = 0 < width < self.MAP_NARROW
        row = getattr(self, "first_steps_row", None)
        if row is not None:
            row.set_orientation(Gtk.Orientation.VERTICAL if narrow else Gtk.Orientation.HORIZONTAL)
            row.set_spacing(10 if narrow else 24)
            row.set_homogeneous(not narrow)
        actions = getattr(self, "empty_actions_row", None)
        if actions is not None:
            actions.set_orientation(Gtk.Orientation.VERTICAL if narrow else Gtk.Orientation.HORIZONTAL)

    def width_changed(self, _width):
        split = self.split
        self.fit()
        if self.split != split:
            self.place_panes()
            self.update_header()
        self.auto_layers()
        self.queue_header_layout()           # narrow: Reports, Help, Settings and Refresh in More
        self.narrow_map_page()
        if getattr(self, "discover", None):
            self.discover.layout()
        compact = 0 < self.window.get_width() < main_tabs.COMPACT_WIDTH
        if compact != getattr(self, "tabs_compact", None):
            self.tabs_compact = compact
            self.update_main_tabs()      # the Projects tab's counts, or one dot in a narrow window
        return False

    auto_layers_key = None       # the situation the map's layers were last chosen for
    wide_layers = None           # the full-size window's layers, kept while the window is narrow

    def real_width(self) -> int:
        """The width the window really got (0 before its first allocation, when split is still the
        monitor's guess)."""
        return getattr(self.window, "last_width", 0) if self.window is not None else 0

    def narrow_window(self) -> bool:
        return window_rules.narrow(self.real_width())

    def show_layers_note(self, key):
        """A short line beside the Show switches while the narrow window chooses them."""
        note = getattr(self, "layers_note", None)
        if note is None:
            return
        if key[0] != "narrow":
            note.set_visible(False)
            return
        text = _("Narrow window: agents and providers")
        note.set_label(text)
        note.set_tooltip_text(text + "\n" + _("Maximize the window for your own choice."))
        note.set_visible(True)

    def auto_layers(self):
        """The map's categories follow the window (window_rules.layers_for). Chosen again only when
        the situation changes, so a Show switch clicked in between stays until then; in the narrow
        window it is not saved."""
        if getattr(self, "side_map", None) is None:
            return
        key = window_rules.layer_situation(self.real_width())
        if key is None or key == self.auto_layers_key:
            return
        # Narrow: more categories switched on scroll sideways instead of squeezing the columns.
        self.side_map.view_columns = window_rules.NARROW_COLUMNS if key[0] == "narrow" else 0
        self.side_map.relayout()
        if self.auto_layers_key == ("wide",):
            self.wide_layers = set(self.map_view.layers)      # back to it when wide again
        self.auto_layers_key = key
        self.show_layers_note(key)
        layers = window_rules.layers_for(key, self.wide_layers, ai_core.map_layers())
        if layers != set(self.map_view.layers):
            self.side_map.set_layers(layers)
            self.set_selection([i for i in self.selection if i in set(self.map_view.selected)])
            self.update_layer_toggles()

    def size_limits(self) -> tuple[int, int]:
        width = getattr(self.window, "last_width", 0) or (self.window.get_width() if self.window is not None else 0)
        if width <= 0:
            geo = self.monitor_geometry() if self.window is not None else None
            width = geo.width if geo is not None else 1920
        return (max(CARD_WIDTH, width),
                max(ai_core.MIN_WINDOW_SIZE[1], monitor_height() - 2 * SCREEN_MARGIN))

    def fit(self):
        """As large as the screen allows (checked on every open: another monitor)."""
        self.card_w, self.list_h = self.size_limits()
        if getattr(self, "side_pane", None) is not None:
            self.split = self.card_w >= SPLIT_WIDTH     # narrower: the map scrolls
        for scroller in self.scrollers:
            # The card fills the window's height; the scrollers only need a small minimum.
            scroller.set_max_content_height(-1)
            scroller.set_min_content_height(SCROLLER_MIN_HEIGHT)
        # A tiling desktop (Hyprland) sizes the window itself. Elsewhere this would shrink the window
        # back to its minimum on every resize and override its saved size on every open.
        if self.window is not None and not desktop.header_moves_window():
            self.window.set_default_size(1, 1)

    # --- screen --------------------------------------------------------------------

    def monitor_geometry(self):
        display = Gdk.Display.get_default()
        surface = self.window.get_surface()
        monitor = display.get_monitor_at_surface(surface) if display and surface else None
        if monitor is None and display is not None and display.get_monitors().get_n_items():
            monitor = display.get_monitors().get_item(0)
        return monitor.get_geometry() if monitor is not None else None

    @staticmethod
    def inside(widget, ancestor) -> bool:
        return widget is not None and (widget == ancestor or widget.is_ancestor(ancestor))



    # --- keys ------------------------------------------------------------------------

    def back_actions(self) -> dict:
        """page name -> what its Back button does."""
        return {"help": self.close_help, "info": self.close_info, "addons": self.close_addons,
                "reorganize": self.close_reorganize, "settings": self.close_settings,
                "connect": self.close_connect, "install": self.close_install,   # an install goes on
                "models": self.close_models, "mcp": self.close_mcp_details, "status": self.close_status,
                "health": self.close_health, "traffic": self.close_traffic, "smartcheck": self.close_smart_check,
                "firstagent": self.close_first_agent,
                "providerconfig": self.close_provider_config,
                "subagents": self.close_subagents,
                "addmcp": self.close_add_mcp, "addskills": self.close_add_skills,
                "askai": self.close_ask_ai, "reports": self.close_reports}

    def editing(self) -> bool:
        """A text field (an entry, a search field, a number field, a text box) has the keyboard."""
        focus = self.window.get_focus()
        if isinstance(focus, Gtk.TextView):
            return focus.get_editable()
        return isinstance(focus, Gtk.Editable) and focus.get_editable()

    def in_search_field(self):
        """The search field (Find in Settings, Reports › Library, Add-ons, Add MCP server, Models) that
        has the keyboard, else None."""
        focus = self.window.get_focus()
        if focus is None:
            return None
        return focus if isinstance(focus, Gtk.SearchEntry) else focus.get_ancestor(Gtk.SearchEntry)

    def on_key_released(self, _controller, keyval, _keycode, _state):
        if keyval in (Gdk.KEY_Shift_L, Gdk.KEY_Shift_R):
            self.map_view.set_shift(False)

    def dialog_open(self) -> bool:
        """An Adw dialog or an agent's task box over the window owns the keyboard: the shell's keys do
        nothing under it (Maprisma: while a window is open, the app's keys wait)."""
        visible = getattr(self.window, "get_visible_dialog", None)
        if callable(visible) and visible() is not None:
            return True
        box = getattr(self, "ai_box", None)      # an agent's task box over the window (run_ai_help)
        return box is not None and not getattr(box, "gone", True)

    def on_key(self, _controller, keyval, _keycode, state):
        if keyval in (Gdk.KEY_Shift_L, Gdk.KEY_Shift_R):
            self.map_view.set_shift(True)
            return False
        if self.dialog_open():
            return False                  # Esc and Ctrl+1/2 belong to the dialog (Cancel, …)
        page = self.page_name()
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        if page == "terminal":
            return False          # Esc, Backspace, Ctrl+… belong to the agent
        if (ctrl and state & Gdk.ModifierType.SHIFT_MASK and keyval in (Gdk.KEY_l, Gdk.KEY_L)
                and not state & (Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK)):
            self.to_map_first(lambda: live_agents.live(self))
            return True
        if ctrl and keyval in (Gdk.KEY_k, Gdk.KEY_K) \
                and not state & (Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK):
            self.open_command_palette()
            return True
        if ctrl and keyval in (Gdk.KEY_question, Gdk.KEY_slash) \
                and not state & (Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK):
            self.open_shortcuts_dialog()
            return True
        if ctrl and keyval in (Gdk.KEY_n, Gdk.KEY_N) and page == "main" and getattr(self, "main_tab", "map") == "projects" \
                and not self.editing():
            ctrl_obj = getattr(self, "projects_ctrl", None)
            if ctrl_obj is not None:
                ctrl_obj.open_card(None)
                return True
        if ctrl and keyval in (Gdk.KEY_1, Gdk.KEY_KP_1, Gdk.KEY_KP_End, Gdk.KEY_2, Gdk.KEY_KP_2, Gdk.KEY_KP_Down) \
                and not state & (Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.SUPER_MASK):
            # Ctrl+1 Projects, Ctrl+2 the AI Map (task 086), also in a text field.
            self.select_tab("projects" if keyval in (Gdk.KEY_1, Gdk.KEY_KP_1, Gdk.KEY_KP_End) else "map")
            return True
        if keyval == Gdk.KEY_F12 and ai_core.setting("screenshot_key") is not False:
            self.take_screenshot()                 # Maprisma's F12: this window, privately, with a note
            return True
        if keyval == Gdk.KEY_F1 and page == "reports":
            self.show_reporting_help()             # F1 on Reports: How reporting works, not Help
            return True
        if keyval == Gdk.KEY_F1 and page != "help":
            self.after_leaving(self.open_help)
            return True
        if keyval == Gdk.KEY_F5 and (page in ("main", "reports", "models") or (page == "setup" and not self.setup_welcome)):
            if page == "main" and getattr(self, "main_tab", "map") == "projects" and getattr(self, "projects_ctrl", None):
                self.projects_ctrl.refresh(profiles=True, force=True)
            else:
                self.reload_setup()
            return True
        if page == "discover" and (keyval == Gdk.KEY_Escape or
                                   keyval == Gdk.KEY_BackSpace and not self.editing()):
            self.discover.back()
            return True
        if keyval in (Gdk.KEY_Escape, Gdk.KEY_BackSpace):
            # A page with a Back button: Esc and Backspace go back, unless a field on it is being
            # edited (then both keys do what they do in the field).
            back = self.back_actions().get(page)
            if back is not None:
                if self.editing():
                    if keyval == Gdk.KEY_Escape and page != "askai":
                        search = self.in_search_field()
                        if search is not None and search.get_text():
                            search.set_text("")       # a search field: Esc clears its search first
                        else:
                            self.window.set_focus(None)   # then leaves the field; the next Esc goes back
                        return True
                    return False
                back()
                return True
            if page == "setup" and keyval == Gdk.KEY_Escape:
                self.close_setup()
                return True
            if page == "main" and keyval == Gdk.KEY_Escape:
                if self.editing():
                    self.window.set_focus(None)   # Esc first leaves the field; the next one closes
                elif self.selection:
                    self.set_selection([])        # Esc clears the selection first
                else:
                    self.close()                  # nothing open: closes as the close button does (task 070)
                return True
        if ctrl and keyval == Gdk.KEY_comma:
            self.after_leaving(self.open_settings)
            return True
        if ctrl and page == "main" and keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add,
                                                    Gdk.KEY_minus, Gdk.KEY_KP_Subtract, Gdk.KEY_0, Gdk.KEY_KP_0):
            self.zoom_map(1 if keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add) else
                          -1 if keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract) else 0)
            return True
        return False

    # --- open / close ------------------------------------------------------------

    def refresh_mcp_list(self):
        """The MCP registry's list, saved in the background for a quick search (setting "mcp_list";
        nothing happens without a connection, it is tried again on the next start)."""
        if ai_core.setting("mcp_list") is False:
            return
        import mcp_registry
        threading.Thread(target=mcp_registry.refresh_list, daemon=True).start()

    def toggle(self):
        """The bar icon: open it, bring it to the front, or (already in front) hide it."""
        if getattr(self, "booting", False):
            self.window.present()           # still starting: it shows, nothing else yet
            return False
        if not self.window.is_visible():
            self.open()
        elif self.window.is_active() or time.monotonic() - self.left_front < 1.0:
            self.hide_window()          # the bar icon only hides: agents running here go on
        else:
            self.window.present()
            desktop.focus_window(desktop.app_id())

    def open(self):
        self.fit()
        if getattr(self, "first_open_pending", False):
            self.window.present()           # opened again before the first open's looks began
            return
        if not getattr(self, "splash_shown", False):
            # The first open: the window with its splash at once, the looks at this PC after its first
            # frame (right after login they can take a while, and nothing would show meanwhile).
            self.window.present()
            try:
                self.show_splash()
            except Exception:               # no splash: everything at once, as without one
                self.splash_shown = True
                self.open_content()
                return
            self.after_first_frame(self.first_open_content)
            self.first_open_pending = True  # set last: an error above leaves nothing pending
            return
        self.open_content()

    def first_open_content(self):
        """The first open's looks, once: the window may have been closed again meanwhile (then it
        stays hidden, the looks still run). The skill folders behind the map's lines are read first, one
        per main-loop turn (graph.skill_way), so the window keeps answering the desktop in between; all
        on this thread, so an add-on reload meanwhile (F5, the Add-ons page) never meets a half read.
        After such a reload or a new collect the rest is left to build."""
        try:
            self.collect()
        except Exception:
            self.first_open_pending = False     # open() set it: a later open tries again instead of only presenting
            raise
        inventory, loaded = self.inventory, self.addons
        pairs = [(command, path) for command, paths in inventory.agent_skills.items() for path in paths]
        ways = {}

        def current() -> bool:
            return self.inventory is inventory and self.addons is loaded

        def step():
            try:
                if not current():
                    pairs.clear()
                elif pairs:
                    command, path = pairs.pop(0)
                    ways[command, path] = graph.skill_way(command, path)
            except Exception:
                pairs.clear()               # build reads them itself
                ways.clear()
            if pairs:
                return True
            self.first_open_pending = False
            if current():
                graph.keep_skill_ways(inventory, ways)
            self.open_content(show=self.window.is_visible(), collected=True)
            return False

        self.first_open_pending = True          # opened again meanwhile: it only comes to the front
        GLib.idle_add(step)

    def after_first_frame(self, then):
        """`then` once the window has been drawn, or after half a second, whichever comes first."""
        state = {"done": False, "handler": 0, "clock": self.window.get_frame_clock()}

        def run(*_args):
            if not state["done"]:
                state["done"] = True
                if state["clock"] is not None and state["handler"]:
                    state["clock"].disconnect(state["handler"])
                GLib.idle_add(lambda: then() and False)
            return False

        if state["clock"] is not None:
            state["handler"] = state["clock"].connect("after-paint", run)
        GLib.timeout_add(500, run)

    def open_content(self, show: bool = True, collected: bool = False):
        if not collected:
            self.collect()
        self.decide_start_tab()          # once, before the map's work: a start on Projects defers it (task 086)
        self.refresh_overview()
        self.refresh_map()
        self.queue_header_layout()       # the status, Ask AI and the counts are known now
        if show:
            self.window.present()
            if self.page_name() == "firstagent" and callable(getattr(self, "first_resume", None)):
                self.first_resume()
        if getattr(self, "splash_counted", True) is False:
            self.splash_counts()
        self.sync_provider_watch()
        if show:
            self.reports_shown()             # observing again before the first poll; the Log refresh goes on
            self.start_gpu_poll()
            self.refresh_project_summary()   # the Projects tab's counts, the map's Used in badges
            self.start_summary_poll()
        # A new agent is looked up only when the user asks for it (map menu); nothing is sent by itself.
        self.ai_check_mcp_updates()
        self.refresh_mcp_list()
        self.check_new_apps()
        self.look_for_addons()
        self.run_health()
        self.launcher_entry_on_open()
        if getattr(self, "setup_pending", False):
            self.setup_pending = False
            GLib.idle_add(self.open_setup)
        # Restore the view and page requested by a restart or launcher.
        view = os.environ.pop("AI_AGENTS_MAP_VIEW", "")
        if view in ai_core.VIEWS:
            self.show_view(view, save=False)
        page = os.environ.pop("AI_AGENTS_MAP_PAGE", "")
        if page == "settings":
            GLib.idle_add(self.open_settings)
        elif page == "reorganize":
            GLib.idle_add(self.open_reorganize)
        elif page.startswith("agent:"):
            agent = next((a for a in self.agent_list if a.command == page[6:]), None)
            if agent is not None:
                GLib.idle_add(lambda: self.open_agent_status(agent) and False)
        elif page.startswith("runtime:"):
            GLib.idle_add(lambda: self.open_runtime_status(page[8:]) and False)
        elif page == "health":
            GLib.idle_add(lambda: self.open_health() and False)
        elif page == "smartcheck":
            GLib.idle_add(lambda: self.open_smart_check() and False)
        elif page == "firstagent":
            GLib.idle_add(lambda: self.open_first_agent() and False)
        elif page == "help":
            GLib.idle_add(lambda: self.open_help() and False)
        elif page.startswith("connect:"):
            # "connect:agent:<command>|runtime:<key>" (or "remove:…"): the page of a drawn line.
            agent_id, _sep, target = page[8:].partition("|")
            GLib.idle_add(lambda: self.on_map_link(agent_id, target) and False)
        elif page.startswith("remove:"):
            agent_id, _sep, target = page[7:].partition("|")
            GLib.idle_add(lambda: self.on_map_link(agent_id, target, remove_only=True) and False)
        elif page == "addmcp":
            GLib.idle_add(lambda: self.open_add_mcp() and False)
        elif page == "addskills":
            GLib.idle_add(lambda: self.open_add_skills() and False)
        elif page.startswith("install:"):
            rt = next((r for r in self.inventory.runtimes if r.key == page[8:]), None)
            if rt is not None:
                GLib.idle_add(lambda: self.open_install(rt, "update" if rt.installed else "install") and False)
        elif page.startswith("models:"):
            rt = next((r for r in self.inventory.runtimes if r.key == page[7:] and r.installed), None)
            if rt is not None:
                GLib.idle_add(lambda: self.open_models(rt) and False)
        elif page in ("help", "help:play"):
            GLib.idle_add(self.open_help)
            if page == "help:play":
                GLib.timeout_add(600, lambda: self.setup_sketch.start() or False)
        elif page == "addmcp":
            GLib.idle_add(self.open_add_mcp)
        elif page == "addskills":
            GLib.idle_add(self.open_add_skills)
        elif page.startswith("agent:"):
            agent = next((x for x in self.agent_list if x.command == page[6:]), None)
            if agent is not None:
                GLib.idle_add(self.open_agent_status, agent)
        elif page.startswith("runtime:"):
            GLib.idle_add(self.open_runtime_status, page[8:])
        elif page.startswith("details:") and mcp_ctl.NAME_RE.match(page[8:]):
            GLib.idle_add(self.open_mcp_details, page[8:])

    def close(self):
        """Closing the window: while agents run here, ask first (stop them, or keep them running
        in the background); then hide."""
        if getattr(self, "booting", False):
            # Still starting (nothing runs here yet): other desktops quit, Omarchy hides.
            self.window.hide() if desktop.stays_in_background() else self.quit()
            return
        if not getattr(self, "close_asked", False) and self.dialog_open():
            return                                 # a question is open (also "still running here"): it answers first
        if getattr(self, "reports_running", None) is not None and not getattr(self, "close_report_ok", False):
            # A topic report being generated: "Cancel the report?" first (Back keeps the window open).
            def cancelled():
                self.close_report_ok = True
                try:
                    self.close()
                finally:
                    self.close_report_ok = False
            self.confirm_leave_reports(cancelled)
            return
        if self.page_name() == "projects" and getattr(self, "close_commit", None) is None:
            # The open project's unsaved changes ask first (Save / Discard / Cancel). A Discard is only
            # carried out once every question of closing has been answered (prepare_leave's commit).
            ctrl = getattr(self, "projects_ctrl", None)
            if ctrl is not None and not ctrl.disposed:
                if ctrl.confirming or ctrl.leaving or getattr(self, "departing", False):
                    return                         # its own question is open
                if ctrl.busy:
                    self.toast(_("Wait for the current step"), 4)
                    return

                def held(commit):
                    if commit is None:
                        return                     # Cancel or a failed save: the page stays as it was
                    self.close_commit = commit
                    self.close()
                ctrl.prepare_leave(held)
                return
        running = [pane for pane in self.sessions.values() if pane.running]
        if running and not getattr(self, "close_asked", False):
            self.ask_close(running)
            return
        self.close_asked = False
        commit, self.close_commit = getattr(self, "close_commit", None), None
        if commit is not None:
            commit()                               # the project's Discard, now that the window closes
        self.hide_window()

    def ask_close(self, running):
        names = ", ".join(pane.agent.name for pane in running)
        dialog = Adw.AlertDialog(heading=_("{0} is still running here").format(names),
                                 body=_("Stop it and close? Its local LLM is then stopped too and frees the graphics "
                                        "card's memory (when no other agent uses it). Or keep it running with the "
                                        "window closed."))
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("keep", _("Keep running"))
        dialog.add_response("stop", _("Stop and close"))
        dialog.set_response_appearance("stop", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("stop")
        dialog.set_close_response("cancel")

        def answered(_dialog, response):
            if response == "stop":
                for pane in running:
                    pane.stop()
            if response in ("stop", "keep"):
                self.close_asked = True
                self.close()
            else:
                self.close_commit = None           # not closed: the open project keeps its changes
        dialog.connect("response", answered)
        dialog.present(self.window)

    def hide_window(self):
        """Hide the window (agents running in it keep running) and remember its size."""
        width, height = self.window.get_width(), self.window.get_height()
        if width >= 400 and height >= 400 and [width, height] != ai_core.setting("window_size"):
            try:
                ai_core.update_settings(window_size=[width, height])
            except OSError:
                pass
        self.stop_gpu_poll()
        if hasattr(self, "stop_summary_poll"):
            self.stop_summary_poll()     # the project counts are read only while the window shows
        if hasattr(self, "reports_hidden"):
            self.reports_hidden()        # the Reports page's timers stop with the window
        self.map_view.set_shift(False)   # Shift may have been let go elsewhere
        self.close_commit = None         # a close not carried out keeps no Discard for later
        self.close_asked = False
        if hasattr(self, "forget_map_mark"):
            self.forget_map_mark()       # no reveal or pulse goes on while hidden
            self.left_page(self.page_name())   # a dictation stops, its transcription is dropped
        page = self.page_name()
        if page == "settings":
            if getattr(self, "return_page", None) == "firstagent":
                self.return_page = None
            self.close_settings()   # never reopen onto the settings page
        elif page == "connect":
            if isinstance(getattr(self, "connecting", None), dict):
                self.connecting.pop("origin_page", None)
            self.close_connect()    # nor onto a half-made connection
        elif page == "install":
            if isinstance(getattr(self, "installing", None), dict):
                self.installing.pop("origin_page", None)
            self.close_install()    # a running install goes on in the background
        guide_navigation.abandon_read(self)
        self.window.hide()
        counts = main_tabs.tab_counts(getattr(self, "project_summary", None))
        ctrl = getattr(self, "projects_ctrl", None)
        projects_active = counts["running"] > 0 or (ctrl is not None and not ctrl.disposed and ctrl.has_active)
        busy = any(pane.running for pane in self.sessions.values()) or bool(self.jobs.active()) \
            or getattr(self, "_setup_busy", False) or projects_active   # project agents run on with the window closed (never quit then)
        if not desktop.stays_in_background() and not busy:
            self.quit()             # other desktops: closing quits, unless agents or downloads still run here

    def _on_map_3d_toggled(self, button):
        self.save_three_d(bool(button.get_active()))

    def _write_bar_status(self, active_agents: int):
        counts = main_tabs.tab_counts(getattr(self, "project_summary", None))
        active = max(0, int(active_agents)) + max(0, int(counts.get("running", 0)))
        attention = max(0, int(counts.get("attention", 0)))
        parts_txt = [_("AI Agents Map")]
        if active > 0:
            parts_txt.append(_("{0} active").format(active))
        if attention > 0:
            parts_txt.append(_("{0} need you").format(attention))
        payload = {"active": active, "attention": attention, "tooltip": " · ".join(parts_txt)}
        if payload == getattr(self, "_last_bar_status", None):
            return
        self._last_bar_status = payload
        try:
            import tempfile
            cache_base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
            status_dir = os.path.join(cache_base, "omarchy-ai-agents-map")
            os.makedirs(status_dir, mode=0o700, exist_ok=True)
            target = os.path.join(status_dir, "bar-status.json")
            fd, tmp = tempfile.mkstemp(prefix=".bar-status-", dir=status_dir)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False)
                os.replace(tmp, target)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        except OSError:
            pass

    def open_command_palette(self):
        """Global Command Palette (Ctrl+K): jump to pages, agents, projects, or quick actions."""
        items: list[tuple[str, str, str, object]] = [
            (_("Projects"), _("Switch to Projects tab (Ctrl+1)"), "page", lambda: self.select_tab("projects")),
            (_("AI Map"), _("Switch to AI Map tab (Ctrl+2)"), "page", lambda: self.select_tab("map")),
            (_("Guided Project Setup"), _("Pick what you want to do & see what your PC can run"), "action",
             lambda: (self.select_tab("projects"), getattr(self, "projects_board", None) and self.projects_board.open_setup_guide())),
            (_("Ask AI"), _("Ask a question about your AI setup"), "page", lambda: self.open_askai()),
            (_("Reports"), _("Activity log, usage, and topic reports"), "page", lambda: self.open_reports()),
            (_("Settings"), _("Configure AI Agents Map (Ctrl+,)"), "page", lambda: self.open_settings()),
            (_("Help"), _("Manual, troubleshooting, and setup help (F1)"), "page", lambda: self.open_help()),
            (_("Setup"), _("Install or configure coding agents and local LLMs"), "page", lambda: self.open_setup()),
            (_("Toggle 2D / 3D Map"), _("Switch between flat 2D and extruded 3D map"), "action",
             lambda: getattr(self, "map_3d_btn", None) and self.map_3d_btn.set_active(not self.map_3d_btn.get_active())),
            (_("Refresh"), _("Rescan agents, models, and projects (F5)"), "action", lambda: self.reload_setup()),
            (_("Keyboard Shortcuts"), _("View all keyboard shortcuts (Ctrl+?)"), "action", lambda: self.open_shortcuts_dialog()),
        ]
        for cmd in self.installed_commands():
            items.append((cmd, _("Focus agent on AI Map"), "agent",
                          lambda c=cmd: (self.select_tab("map"), self.side_map.set_focused(f"agent:{c}"))))
        ctrl_obj = getattr(self, "projects_ctrl", None)
        if ctrl_obj is not None:
            for proj in (ctrl_obj.projects or ()):
                title = str(proj.get("title") or proj.get("id") or "")
                if title:
                    items.append((title, _("Open project"), "project",
                                  lambda p=proj: (self.select_tab("projects"), ctrl_obj.open_card(p))))

        dialog = Adw.Dialog()
        dialog.set_title(_("Command Palette"))
        dialog.set_content_width(480)
        dialog.set_content_height(420)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(14)
        box.set_margin_end(14)

        entry = Gtk.SearchEntry(placeholder_text=_("Jump to agent, project, page, or action…"))
        box.append(entry)
        listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        listbox.add_css_class("boxed-list")
        scroller = Gtk.ScrolledWindow(vexpand=True)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_child(listbox)
        box.append(scroller)

        visible_actions: list = []

        def rebuild(*_a):
            q = entry.get_text().strip().lower()
            while (child := listbox.get_first_child()) is not None:
                listbox.remove(child)
            visible_actions.clear()
            for title, subtitle, kind, action in items:
                if q and q not in f"{title} {subtitle} {kind}".lower():
                    continue
                row = Adw.ActionRow(title=GLib.markup_escape_text(title),
                                    subtitle=GLib.markup_escape_text(subtitle))
                row.set_activatable(True)
                listbox.append(row)
                visible_actions.append(action)
                if len(visible_actions) >= 25:
                    break
            first = listbox.get_row_at_index(0)
            if first is not None:
                listbox.select_row(first)

        def run_row(row):
            idx = row.get_index() if row is not None else -1
            if 0 <= idx < len(visible_actions):
                act = visible_actions[idx]
                dialog.close()
                act()

        entry.connect("search-changed", rebuild)
        entry.connect("activate", lambda *_a: run_row(listbox.get_selected_row() or listbox.get_row_at_index(0)))
        listbox.connect("row-activated", lambda _lb, row: run_row(row))
        rebuild()
        dialog.set_child(box)
        dialog.present(self.window)
        entry.grab_focus()

    def open_shortcuts_dialog(self):
        """Keyboard shortcuts cheat sheet (Ctrl+?)."""
        shortcuts = [
            (_("Navigation"), [
                ("Ctrl+K", _("Open Command Palette")),
                ("Ctrl+1", _("Switch to Projects")),
                ("Ctrl+2", _("Switch to AI Map")),
                ("Ctrl+,", _("Open Settings")),
                ("F1", _("Open Help")),
                ("Esc / Backspace", _("Go back or clear selection")),
            ]),
            (_("Projects & Map"), [
                ("Ctrl+N", _("New project (on Projects tab)")),
                ("F5", _("Refresh agents, models, and projects")),
                ("Ctrl++ / Ctrl+- / Ctrl+0", _("Zoom map in / out / 100%")),
                ("F12", _("Save private window screenshot")),
                ("Ctrl+?", _("Show keyboard shortcuts")),
            ]),
        ]
        if hasattr(Adw, "ShortcutsDialog") and hasattr(Adw, "ShortcutsSection") and hasattr(Adw, "ShortcutsItem"):
            dlg = Adw.ShortcutsDialog()
            for sec_title, pairs in shortcuts:
                sec = Adw.ShortcutsSection(title=sec_title)
                for accel, desc in pairs:
                    sec.add(Adw.ShortcutsItem(title=desc, accelerator=accel))
                dlg.add(sec)
            dlg.present(self.window)
            return
        dlg = Adw.Dialog()
        dlg.set_title(_("Keyboard Shortcuts"))
        dlg.set_content_width(420)
        dlg.set_content_height(360)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(14)
        box.set_margin_bottom(14)
        box.set_margin_start(16)
        box.set_margin_end(16)
        for sec_title, pairs in shortcuts:
            lbl = Gtk.Label(label=sec_title, xalign=0)
            lbl.add_css_class("heading")
            box.append(lbl)
            for accel, desc in pairs:
                row = Gtk.Box(spacing=12)
                k = Gtk.Label(label=accel, xalign=0)
                k.add_css_class("monospace")
                d = Gtk.Label(label=desc, xalign=0, hexpand=True)
                row.append(k)
                row.append(d)
                box.append(row)
        dlg.set_child(box)
        dlg.present(self.window)


def main():
    ai_core.drop_agent_session_vars()       # started from an agent's terminal: nothing here inherits its session
    ai_core.add_user_program_dirs()         # started from the launcher: agents installed with mise are found
    # Always "AI Agents Map": the core modules take the name from identity.py.
    app = AgentsMap()
    atexit.register(cleanup_pid)
    atexit.register(app.stop_setup_job)
    # Ending AI Agents Map ends the agents running in it too (and so frees their local LLMs).
    atexit.register(lambda: [pane.stop_now() for pane in getattr(app, "sessions", {}).values()])
    return app.run()


if __name__ == "__main__":
    sys.exit(main())
