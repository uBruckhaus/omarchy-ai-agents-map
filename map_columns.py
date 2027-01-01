"""Per-column preferences and view ordering. The stored box order stays manual."""
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk
from i18n import _


def preferences(layout):
    layout = layout if isinstance(layout, dict) else {}
    priority = layout.get("priority_columns")
    widths = layout.get("widths")
    return ({c for c in priority if type(c) is int and c in range(4)} if isinstance(priority, list) else set(),
            {c: widths[str(c)] for c in range(4) if isinstance(widths, dict)
             and type(widths.get(str(c))) is int and 120 <= widths[str(c)] <= 420})


def connected(graph):
    # A provider listing a model does not mean an agent uses that model.
    return {ident for edge in graph.edges if not edge.failed and edge.kind in
            ("uses", "available", "mcp", "skills", "default") for ident in (edge.source, edge.target)}


def ordered(view, column, nodes):
    if column not in getattr(view, "priority_columns", ()):
        return nodes
    links = view.connected_ids

    def rank(node):
        if node.kind == "more":
            return 3
        if node.status == "missing":
            return 2
        if node.id in links or (node.kind == "model" and node.active):
            return 0
        if node.dim or (node.kind == "model" and not node.group):
            return 2
        return 1

    return sorted(nodes, key=rank)


def focused(host, column, items, identify):
    view = getattr(host, "side_map", None)
    if not getattr(host, "setup_focus", None) or not getattr(view, "graph", None):
        return items
    order = [n.id for key, group in view.all_groups(column) for n in ordered(view, column, group)]
    index = {name: i for i, name in enumerate(order)}
    return sorted(items, key=lambda item: index.get(identify(item), len(order)))


class Headers:
    """Native buttons over the drawing. Keep focus and popovers across redraws."""
    def __init__(self, host, overlay):
        self.host = host
        self.view = host.side_map
        self.rows = {}
        self.pending = False
        for column in range(4):
            row = Gtk.Box(halign=Gtk.Align.START, valign=Gtk.Align.START, visible=False)
            sort = Gtk.MenuButton(icon_name="view-sort-ascending-symbolic")
            menu = Gtk.Popover()
            sort.set_popover(menu)
            menu.connect("show", lambda pop, c=column: self.options(pop, c))
            action = Gtk.Button(icon_name="list-add-symbolic" if column in (0, 3) else "application-x-addon-symbolic")
            title = (_("Add an MCP server or skill"), _("Manage agents"), _("Manage providers"), _("Add a model"))[column]
            action.set_tooltip_text(title)
            action.connect("clicked", self.activate, column)
            for widget in (sort, action):
                widget.add_css_class("flat")
                widget.add_css_class("am-column-control")
                row.append(widget)
            self.rows[column] = row, sort
            overlay.add_overlay(row)

    def schedule(self):
        if not self.pending:
            self.pending = True
            GLib.idle_add(self.update)

    def update(self):
        self.pending = False
        view = self.view
        for column, (row, sort) in self.rows.items():
            rect = view.summaries.get(column)
            if not rect or rect[2] * view.zoom < 110 or rect[3] * view.zoom < 28:
                row.set_visible(False)
                continue
            x, y, w, h = rect
            row.set_margin_start(round((x + w) * view.zoom) - 62)
            row.set_margin_top(max(0, round((y + h / 2) * view.zoom) - 14))
            row.set_visible(True)
            active = column in view.priority_columns
            sort.set_icon_name("view-sort-descending-symbolic" if active else "view-sort-ascending-symbolic")
            mode = _("Installed & connected first") if active else _("Manual order")
            sort.set_tooltip_text(view.column_titles[column] + " · " + mode + " · " + _("Column width"))
        return False

    def options(self, popover, column, dialog=None):
        view = self.view
        priority = column in view.priority_columns

        def change(enabled):
            if enabled:
                view.priority_columns.add(column)
            else:
                view.priority_columns.discard(column)
            view.layout_changed()

        def width(value):
            if value:
                view.column_widths[column] = value
            else:
                view.column_widths.pop(column, None)
            view.layout_changed()

        def item(title, action):
            return self.host.menu_item(title, popover, action)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        box.append(self.host.menu_note(view.column_titles[column]))
        for enabled, title in ((False, _("Manual order")), (True, _("Installed & connected first"))):
            box.append(item(("✓  " if priority == enabled else "    ") + title, lambda e=enabled: change(e)))
        box.append(Gtk.Separator())
        box.append(self.host.menu_note(_("Column width")))
        for value in (0, 180, 260, 340):
            title = f"{value} px" if value else _("Automatic")
            checked = view.column_widths.get(column, 0) == value
            box.append(item(("✓  " if checked else "    ") + title, lambda v=value: width(v)))
        box.append(Gtk.Separator())
        def browse():
            if dialog:
                dialog.close()
            self.host.open_column(column)

        box.append(item(_("Browse") + " · " + view.column_titles[column], browse))
        popover.set_child(box)

    def overview(self):
        """Keep all controls reachable with a tall map or very small zoom."""
        from gi.repository import Adw
        dialog = Adw.Dialog(title=_("Map columns"), content_width=375, content_height=285)
        layout = Adw.ToolbarView()
        layout.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_start=12, margin_end=12)
        for column, title in self.view.column_titles.items():
            button = Gtk.MenuButton(label=title)
            popover = Gtk.Popover()
            button.set_popover(popover)
            popover.connect("show", lambda pop, c=column: self.options(pop, c, dialog))
            box.append(button)
        layout.set_content(Gtk.ScrolledWindow(child=box, hscrollbar_policy=Gtk.PolicyType.NEVER))
        dialog.set_child(layout)
        dialog.present(self.host.window)

    def activate(self, button, column):
        if column in (1, 2):
            self.host.open_column(column)
            return
        menu = self.host.context_popover(button, (0, 0, button.get_width(), button.get_height()))
        if column == 0:
            choices = [(_("Add MCP server"), self.host.open_add_mcp), (_("Add skills"), self.host.open_add_skills)]
        else:
            import llm_engine
            choices = [(r.name, lambda key=r.key: self.host.map_add("model", key))
                       for r in self.host.inventory.runtimes if r.installed and llm_engine.of(r).models_page]
            if not choices:
                choices = [(_("Set up a local provider"), lambda: self.host.open_column(2))]
        self.host.show_menu(menu, self.view.column_titles[column],
                            [[self.host.menu_item(label, menu, action) for label, action in choices]])
