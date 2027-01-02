"""Discover inside the native map window. Keep result and detail lifetimes separate."""
import shlex
import threading
from dataclasses import replace

from gi.repository import GLib, Gtk, Pango

import acp_detection
import connect
import discover
from discover import ACP, MCP, SKILLS
import mcp_catalog
import mcp_ctl
import mcp_tools
import skills_ctl
import skills_web


def column(spacing=10):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)


def label(box, text, style="am-detail-value"):
    widget = Gtk.Label(label=text, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                       hexpand=True, max_width_chars=1)
    widget.add_css_class(style)
    box.append(widget)
    return widget


def button(box, title, action, primary=False):
    widget = Gtk.Button()
    caption = Gtk.Label(label=title, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
    widget.set_child(caption)
    widget.set_size_request(-1, 36)
    widget.add_css_class("am-small-btn")
    if primary:
        widget.add_css_class("am-primary")
    widget.connect("clicked", lambda *_: action())
    box.append(widget)
    return widget


def run(task, done):
    def work():
        try:
            answer = task()
        except (OSError, ValueError, RuntimeError, TypeError, LookupError, AttributeError, OverflowError):
            answer = None
        GLib.idle_add(done, answer)
    threading.Thread(target=work, daemon=True).start()


class DiscoverPage:
    kinds = ("All", MCP, SKILLS, ACP)
    sources = ("All", "Connected", "On this PC", "Online")

    def __init__(self, host):
        self.host = host
        import i18n
        self.lang = i18n.current()
        self.widget = column()
        self.selection = self.search = None
        self.origin = "main"
        self.setup()

    def tr(self, key):
        return discover.translate(key, self.lang)

    def setup(self):
        tr = self.tr
        self.host.clear_box(self.widget)
        title = Gtk.Label(label=tr("Discover").upper(), hexpand=True)
        languages = Gtk.DropDown.new_from_strings([c.upper() for c in discover.LANGS])
        languages.set_selected(discover.LANGS.index(self.lang))
        languages.connect("notify::selected", self.change_language)
        header = self.host.page_header(title, self.back, tr("Back"), end=(languages,), back_caption=tr("Back"))
        self.widget.append(header)
        panes = Gtk.Box(spacing=18, vexpand=True, homogeneous=True)
        self.widget.append(panes)
        left = column()
        self.left = Gtk.ScrolledWindow(child=left, hscrollbar_policy=Gtk.PolicyType.NEVER)
        panes.append(self.left)
        self.details = column(12)
        self.details.add_css_class("am-model-card")
        self.right = Gtk.ScrolledWindow(child=self.details, hscrollbar_policy=Gtk.PolicyType.NEVER)
        panes.append(self.right)
        label(left, tr("Use a tool to access an app or folder. Choose a skill for reusable instructions."))
        button(left, tr("Quick start"), self.guide, True)
        line = Gtk.Box(spacing=8)
        left.append(line)
        self.query = Gtk.Entry(placeholder_text=tr("Search"), max_length=100, hexpand=True)
        self.host.guard_text_field(self.query)
        line.append(self.query)
        button(line, tr("invoices"), lambda: self.query.set_text(tr("invoices"))).get_child().set_wrap(False)
        self.filters = filters = Gtk.Box(spacing=8, homogeneous=True)
        left.append(filters)
        self.kind = Gtk.DropDown.new_from_strings(list(map(tr, self.kinds)))
        self.source = Gtk.DropDown.new_from_strings(list(map(tr, self.sources)))
        for dropdown in (self.kind, self.source):
            filters.append(dropdown)
            dropdown.connect("notify::selected", self.filter)
        label(left, tr("Search online sends your words to the MCP registry and skills.sh."), "am-agent-detail")
        self.online = button(left, tr("Search online"), self.start_search)
        self.status = label(left, "", "am-section-heading")
        self.rows = column(6)
        left.append(self.rows)
        self.query.connect("changed", self.edit)
        self.query.connect("activate", lambda *_: self.first_result())
        self.hint()

    def change_language(self, dropdown, *_):
        query = self.query.get_text()
        self.lang = discover.LANGS[dropdown.get_selected()]
        self.selection = self.search = None
        self.setup()
        self.query.set_text(query)
        self.edit()
        self.query.grab_focus()

    def open(self, pick=None):
        current = self.host.page_name()
        if current == "discover":
            return
        self.origin = current if current in ("connect", "addmcp", "addskills", "projects", "providerconfig") else "main"
        self.selection = self.search = None
        self.kind.set_selected(0)
        self.source.set_selected(0)
        self.query.set_text(pick.title if pick else "")
        self.host.show_page("discover")
        self.edit()
        self.query.grab_focus()
        if pick:
            self.select(next(i for i in self.items if i.source == "pick" and i.data.key == pick.key))

    def leave(self):
        self.search = self.selection = None
        self.host.clear_box(self.details)
        self.host.clear_box(self.rows)
        self.items = []

    def back(self):
        if self.selection is None:
            self.host.show_page(self.origin)
        else:
            self.selection = None
            self.hint()
            self.layout()
            self.query.grab_focus()

    def first_result(self):
        (self.rows.get_first_child() or self.query).grab_focus()

    def guide(self):
        """An inert practice connection. Only Inspect leaves the demonstration."""
        tr, box = self.tr, self.details
        self.selection = object()
        self.host.clear_box(box)
        back = button(box, "‹  " + tr("Results"), self.back)
        label(box, tr("What do you want to do?"), "am-model-title")
        keys = list(discover.TASKS)
        choice = Gtk.DropDown.new_from_strings([tr(discover.TASKS[k][0]) for k in keys])
        key = discover.goal(self.query.get_text(), tr)
        if key in keys:
            choice.set_selected(keys.index(key))
        box.append(choice)
        local = Gtk.CheckButton(label=tr("Prefer a local model"), active=True)
        paid = Gtk.CheckButton(label=tr("Consider paid plans"))
        box.append(local)
        box.append(paid)
        content = column()
        box.append(content)
        ram, vram = discover.available_ram(), getattr(self.host, "guide_vram", None)

        def size(n):
            return f"{n / 2**30:.1f} GiB" if n else tr("Unknown")

        def update(*_):
            self.host.clear_box(content)
            paid.set_visible(not local.get_active())
            key = keys[choice.get_selected()]
            pick = next(p for p in mcp_catalog.PICKS if p.key == key)
            label(content, tr("Recommended") + " · " + pick.title, "am-section-heading")
            label(content, tr(discover.TASKS[key][1]))
            agent = next((a for a in self.host.agent_list if a.installed and mcp_ctl.supported(a.command)), None)
            label(content, tr("Agent") + " · " + agent.name if agent else tr("Choose an agent with MCP support in Setup."))
            if local.get_active():
                label(content, f"RAM {size(ram)} ({tr('Available')}) · VRAM {size(vram)}")
                if (vram or 0) >= 8 * 2**30:
                    route = "Try a 4-bit 7B model with tool support. Check free GPU memory first."
                elif (ram or 0) >= 6 * 2**30:
                    route = "Try a small 4-bit 3B model with tool support. Check memory before loading."
                else:
                    route = "Check available memory before choosing a small local model with tool support."
            elif paid.get_active():
                route = "Use an online model with tool support. Check the price and sharing rules first."
            else:
                route = "Check for a free plan with tool support. Review its limits and sharing rules."
            label(content, tr(route), "am-agent-detail")
            label(content, tr("Try a sample connection. Nothing is installed or saved."))
            status = label(content, pick.title + "   →   " + tr("Example agent"))
            step = 0

            def advance():
                nonlocal step
                step = (step + 1) % 3
                status.set_label((pick.title + "   →   " + tr("Example agent"),
                                  tr("The example agent will be able to use {0}.").format(pick.title),
                                  tr("Connected") + " · " + pick.title)[step])
                sample.get_child().set_label(tr(("Preview", "Connect", "Undo")[step]))

            sample = button(content, tr("Preview"), advance, True)
            button(content, tr("Discover") + " · " + pick.title,
                   lambda: self.select(discover.Item("pick", MCP, pick.title, tr(pick.about), pick)))

        choice.connect("notify::selected", update)
        local.connect("toggled", update)
        paid.connect("toggled", update)
        update()
        self.layout()
        self.right.get_vadjustment().set_value(0)
        back.grab_focus()

    def hint(self):
        self.host.clear_box(self.details)
        label(self.details, self.tr("Example"), "am-section-heading")
        label(self.details, self.tr("For one invoice, attach it directly. To find many invoices, try Filesystem. For a monthly summary, look for a skill."))

    def layout(self):
        width = self.host.window.get_width()
        font = self.widget.get_pango_context().get_font_description().get_size() / Pango.SCALE
        wide = width >= 940 and font <= 22
        self.filters.set_orientation(Gtk.Orientation.VERTICAL if width < 720 or font > 22
                                     else Gtk.Orientation.HORIZONTAL)
        self.left.set_visible(wide or self.selection is None)
        self.right.set_visible(wide or self.selection is not None)

    def edit(self, *_):
        self.search = None
        if self.source.get_selected() == 3:
            self.source.set_selected(0)
        self.filter()

    def filter(self, *_):
        self.selection = None
        if self.kind.get_selected() == 3 and self.source.get_selected() in (1, 3):
            self.source.set_selected(0)
        self.source.set_sensitive(self.kind.get_selected() != 3)
        self.hint()
        self.layout()
        self.render()
        self.left.get_vadjustment().set_value(0)

    def render(self):
        tr, host = self.tr, self.host
        query = self.query.get_text().strip()
        kind, where = self.kinds[self.kind.get_selected()], self.sources[self.source.get_selected()]
        rows = list(discover.inventory(host.inventory, host.agent_list, host.found_mcp, host.found_skills, tr))
        note = ""
        if self.search:
            rows.extend(self.search.rows.values())
            if self.search.pending:
                note += " · " + tr("Searching…")
            for failed in sorted(self.search.errors):
                note += " · " + ("skills.sh" if failed == SKILLS else "MCP") + " · " + tr("Check your connection and try again.")
        self.online.set_sensitive(bool(query) and kind != ACP and not (self.search and self.search.pending))
        self.items = [r for r in rows if r.matches(query, kind, where, tr)]
        self.status.set_label(f"{tr('Results')} · {len(self.items)}{note}")
        host.clear_box(self.rows)
        for item in self.items:
            row = Gtk.Button()
            row.add_css_class("am-choice")
            content = column(5)
            content.add_css_class("am-choice-card")
            row.set_child(content)
            source = {"pick": "Recommended", "online": "MCP registry" if item.kind == MCP else "skills.sh"}.get(
                item.source, "Connected" if item.connected else "On this PC")
            label(content, tr(item.kind) + "   ·   " + tr(source), "am-agent-detail")
            label(content, skills_web.clean_text(item.title, 160), "am-model-title")
            label(content, skills_web.clean_text(item.about, 180))
            row.connect("clicked", lambda _, r=item: self.select(r))
            self.rows.append(row)
        if not self.items and not note:
            label(self.rows, tr("Enter a search and choose Search online." if where == "Online" and not self.search
                                else "No matches. Try fewer words or change the filters."))
        if self.search and self.search.cursor and not self.search.pending and kind in ("All", MCP) and where in ("All", "Online"):
            button(self.rows, tr("Show more"), lambda: self.start_search(more=True))

    def start_search(self, more=False):
        if more:
            self.search.pending.add(MCP)
        else:
            query = self.query.get_text().strip()
            if not query:
                return
            self.search = discover.Directories(query)
            self.source.set_selected(3)
        self.filter()
        request = self.search

        def done(kind, answer):
            if self.search is request:
                request.receive(kind, answer)
                self.render()
        for kind in tuple(request.pending):
            run(lambda k=kind: request.request(k), lambda result, k=kind: done(k, result))

    def action(self, box, title, task, success, failure="Could not load this item. Try again."):
        token = self.selection
        status = label(box, "", "am-agent-detail")

        def start():
            trigger.set_sensitive(False)
            status.set_label(self.tr("Searching…"))
            run(task, done)

        def done(result):
            if self.selection is not token:
                return
            if result is None:
                status.set_label(self.tr(failure))
                trigger.set_sensitive(True)
            else:
                status.set_label("")
                success(result)
        trigger = button(box, self.tr(title), start)

    def select(self, item):
        self.selection = object()
        tr, data, box = self.tr, item.data, self.details
        self.host.clear_box(box)
        back = button(box, "‹  " + tr("Results"), self.back)
        label(box, skills_web.clean_text(item.title, 200), "am-model-title")
        label(box, skills_web.clean_text(item.about, 1024))
        if item.source == "saved":
            self.saved(item)
        elif item.kind == ACP:
            self.editor(data)
        elif item.source == "found":
            label(box, tr("Review the program and its arguments before connecting it. Its permissions are unknown."
                          if item.kind == MCP else "Review the skill folder before sharing it with an agent."))
            button(box, tr("Manage access"), lambda: self.found(item))
        elif item.kind == SKILLS:
            self.skill(data)
        elif item.source == "pick":
            label(box, tr("Source") + " · " + data.maker + "\n" + data.repository, "am-agent-detail")
            label(box, tr("Needs") + " · " + tr(data.needs))
            label(box, tr("Example") + "\n" + "\n".join(map(tr, data.tries)))
            label(box, tr("The publisher name alone cannot tell you whether the code is safe."), "am-agent-detail")
            if data.key == "filesystem":
                self.filesystem()
            else:
                label(box, tr("Checks versions with npm and PyPI and may refresh the MCP registry. No server starts."))
                self.action(box, "Check setup online", lambda: mcp_catalog.resolve(data),
                            lambda result: self.catalog(result, data))
        else:
            label(box, tr("The publisher name alone cannot tell you whether the code is safe."))
            button(box, tr("Command and settings"), lambda: self.catalog(data))
        self.layout()
        back.grab_focus()
        self.right.get_vadjustment().set_value(0)

    def catalog(self, server, pick=None):
        host = self.host
        host.open_add_mcp()
        key = "picks" if pick else "web"
        host.add_tab_buttons[key].set_active(True)
        host.server_page(key, server, pick)
        host.add_advanced.set_expanded(True)

    def found(self, item):
        if item.kind == MCP:
            self.host.open_add_mcp()
            self.host.add_tab_buttons["local"].set_active(True)
            self.host.use_found(item.data)
        else:
            self.host.open_add_skills()
            self.host.use_skill_set(item.data)

    def saved(self, item):
        host, data, box, tr = self.host, item.data, self.details, self.tr
        tool = item.kind == MCP
        label(box, tr("Check the command or address for each agent. Even local tools can send results to an online assistant."
                      if tool else "Every agent reading this folder can use its skills. Check SKILL.md for commands and review any scripts before use."))
        label(box, tr("Connected") + " · " + (", ".join(data.agents) or "—"))
        details = host.server_details_action(data) if tool else lambda: host.open_skills_details(data.path)
        button(box, tr("Details"), details)
        label(box, tr("Manage access"), "am-section-heading")
        label(box, tr("Undo restores local changes. It cannot recall shared data or reverse actions in another service."))
        for agent in host.agent_list:
            if not agent.installed:
                continue
            if tool and mcp_ctl.supported(agent.command):
                if agent.command not in data.agents and mcp_ctl.is_connected(agent.command, data.name):
                    continue
                button(box, agent.name, host.server_action(data, lambda a=agent: host.open_mcp_connect(
                    "agent:" + a.command, data.name, server_id=data.id)))
            elif not tool and skills_ctl.own_dir(agent.command):
                button(box, agent.name, lambda a=agent: host.open_skills_connect("agent:" + a.command, data.path))

    def editor(self, agent):
        box, tr = self.details, self.tr
        facts = acp_detection.detect_agent_acp(agent.command, installed=True)
        label(box, tr("ACP lets a code editor talk to this agent. Check the link in your editor. Maprisma only looked for local files."))
        label(box, tr("Agent software found" if facts["ready"] else "Helper needed") + " · " + (facts["companion"] or agent.command))
        label(box, tr("This agent supports ACP in managed projects." if facts["project_ready"] else
                      "ACP is unavailable for managed projects with this setup."))
        clients = acp_detection.detect_acp_clients()
        label(box, ", ".join(c["name"] + (" · " + tr("settings found") if c["acp_configured"] else "")
                             for c in clients) or tr("No editor detected."))
        button(box, tr("Details"), lambda: self.host.open_agent_status(agent))

    def skill(self, skill):
        box, tr = self.details, self.tr
        label(box, tr("Useful for repeated tasks. For a single request, try giving the instructions directly."))
        label(box, tr("Check audits sends the repository and skill name to skills.sh. Results may cover a different version."))
        reports = column()
        box.append(reports)

        def audits(rows):
            if not rows:
                label(reports, tr("No audit results available. Check the source and instructions."))
            for provider, verdict, date, summary in rows:
                label(reports, f"{provider} · {verdict} · {date or '—'}\n{summary}")

        self.action(box, "Check audits", lambda: skills_web.audits(skill), audits)
        label(box, tr("Download a temporary copy from GitHub to see what this skill does. Nothing runs or gets installed."))
        snapshot = replace(skill)

        def inspect(files):
            listing, instructions, truncated = skills_web.inspection(files)
            label(box, snapshot.commit, "am-agent-detail")
            label(box, tr("Check the tools, commands and data the instructions ask your agent to use, even if there are no scripts."))
            label(box, listing)
            label(box, "SKILL.md", "am-section-heading")
            label(box, instructions)
            if truncated:
                label(box, tr("The instructions are incomplete. Check the original SKILL.md on GitHub before installing."))
            label(box, tr("Selected agents will have access to all current and future skills in this folder."))
            label(box, tr("For other agents, use Connections after installing."))
            button(box, tr("Review installation"), lambda: self.host.review_skill(snapshot, files), True)
        self.action(box, "Download for review", lambda: skills_web.fetch(snapshot), inspect,
                    "Download failed. Try again or choose another source.")

    def filesystem(self):
        host, box, tr = self.host, self.details, self.tr
        label(box, tr("Folder"), "am-section-heading")
        folder = Gtk.Entry(placeholder_text="~/Documents")
        host.guard_text_field(folder)
        box.append(folder)
        mode = Gtk.DropDown.new_from_strings([tr("Read only"), tr("Read and write")])
        box.append(mode)
        consent = Gtk.CheckButton()
        consent.set_child(Gtk.Label(label=tr("I understand that this server can change files."), wrap=True))
        box.append(consent)
        label(box, tr("An online agent may send local results to its provider."))
        label(box, tr("Agents"), "am-section-heading")
        checks = {}
        for agent in host.agent_list:
            if agent.installed and mcp_ctl.supported(agent.command):
                checks[agent.command] = Gtk.CheckButton(label=agent.name)
                box.append(checks[agent.command])
        if not checks:
            label(box, tr("No matching agents are installed."))
        label(box, tr("This may download and run the program with your permissions and any credentials you provided."))
        command = label(box, "")
        result = label(box, "", "am-agent-detail")
        token = self.selection
        revision = None

        def entry():
            return discover.filesystem(folder.get_text(), bool(mode.get_selected()), consent.get_active())

        def test():
            request = revision
            try:
                config = entry()
            except (OSError, ValueError, RuntimeError):
                changed()
                return
            probe.set_sensitive(False)
            result.set_label(tr("Searching…"))

            def done(answer):
                if self.selection is token and revision is request:
                    probe.set_sensitive(True)
                    result.set_label(tr("Check your connection and try again.") if answer is None else
                                     f"{tr('Tools')} · {len(answer['tools'])}")
            run(lambda: mcp_tools.ask(config), done)

        def plan():
            config = entry()
            return connect.merge([mcp_ctl.plan(key, "filesystem", entry=config)
                                  for key, check in checks.items() if check.get_active()])

        def preview():
            host.clear_box(review)
            try:
                proposal = plan()
            except (ValueError, OSError, RuntimeError) as error:
                label(review, str(error))
                return
            label(review, tr("Agents") + " · " + ", ".join(k for k, c in checks.items() if c.get_active()))
            label(review, proposal.diff())
            self.right.get_vadjustment().set_value(self.right.get_vadjustment().get_upper())
            label(review, tr("Undo restores local changes. It cannot recall shared data or reverse actions in another service."))

            def apply():
                if self.selection is not token or not host.rule_allows("install", "mcp", "filesystem"):
                    return
                try:
                    if plan() != proposal:
                        preview()
                        return
                    backup = connect.apply(proposal)
                except (ValueError, OSError, RuntimeError) as error:
                    label(review, str(error))
                    return
                host.found_mcp = None
                host.collect()
                host.refresh_overview()
                host.refresh_map()
                self.selection = None
                self.filter()
                host.show_undo("Filesystem", backup)
            button(review, tr("Cancel"), lambda: host.clear_box(review))
            if not proposal.empty():
                button(review, tr("Apply"), apply, True)

        probe = button(box, tr("Start and list tools"), test)
        show = button(box, tr("Preview"), preview, True)
        review = column()
        box.append(review)

        def refresh(*_):
            nonlocal revision
            revision = object()
            host.clear_box(review)
            result.set_label("")
            consent.set_visible(bool(mode.get_selected()))
            try:
                config = entry()
                command.set_label(shlex.join([config["command"], *config["args"]]))
                valid = True
            except (ValueError, OSError, RuntimeError) as error:
                command.set_label(tr("Review write access first." if str(error) == "Review write access first."
                                     else "Choose folder"))
                valid = False
            show.set_sensitive(valid and any(c.get_active() for c in checks.values()))
            probe.set_sensitive(valid)

        def changed(*_):
            consent.set_active(False)
            refresh()
        folder.connect("changed", changed)
        mode.connect("notify::selected", changed)
        consent.connect("toggled", refresh)
        for check in checks.values():
            check.connect("toggled", changed)
        refresh()
