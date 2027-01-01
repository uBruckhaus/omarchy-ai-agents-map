"""Small keyboard-accessible views over the map's current snapshot."""
from gi.repository import Adw, GLib, Gtk

import agent_details
import context_estimates
from discover_page import button, column, label, run
from i18n import _
from skills_web import clean_text


def dialog(title):
    view = Adw.Dialog(title=title, content_width=526, content_height=644)
    layout = Adw.ToolbarView()
    layout.add_top_bar(Adw.HeaderBar())
    body = column(12)
    body.add_css_class("am-settings")
    body.set_margin_start(14)
    body.set_margin_end(14)
    body.set_margin_bottom(14)
    layout.set_content(Gtk.ScrolledWindow(child=body, hscrollbar_policy=Gtk.PolicyType.NEVER))
    view.set_child(layout)
    return view, body


def leave(view, action):
    # Wait until this dialog releases focus before presenting a review or a menu.
    view.connect("closed", lambda *_: action())
    view.close()


def summary(host, command):
    pane = host.sessions.get(command)
    active = bool((pane and pane.running) or host.running.get(command) or getattr(host, "agent_outside", {}).get(command))
    state = _("Working") if command in host.working_agents else _("Running") if active else _("Idle")
    info = host.agent_infos.get(command)
    lines = [state]
    if info:
        lines.extend(filter(None, (info.plan, info.model)))
        today = [f"{value:,} {name}" for name, value in (
            (_("prompts"), info.today_prompts), (_("sessions"), info.today_sessions),
            (_("tokens"), info.today_tokens)) if value is not None]
        if today:
            lines.append("\n" + _("Today") + " · " + " · ".join(today))
        if info.limits:
            lines.append("\n" + agent_details.battery_tip(info.limits))
    return active, " · ".join(lines).replace(" · \n", "\n")


def live(host):
    view, body = dialog(_("Live agents"))
    agents = [a for a in host.agent_list if a.installed]
    agents.sort(key=lambda a: (a.command not in host.working_agents, not summary(host, a.command)[0]))
    rows = []

    def add(agent):
        cmd = agent.command
        card = column(6)
        card.add_css_class("am-model-card")
        body.append(card)
        label(card, agent.name, "am-model-title")
        status = label(card, "")
        actions = Gtk.Box(spacing=6, homogeneous=True)
        card.append(actions)

        def open_session():
            if summary(host, cmd)[0]:
                leave(view, lambda: host.show_terminals(cmd))
            elif not last[0]:  # never turn a stale Terminal click into Start
                leave(view, lambda: host.start_agent(agent))

        last = [False]
        terminal = button(actions, "", open_session, True)
        button(actions, _("Details"), lambda: leave(view, lambda: host.open_agent_status(agent)))
        if host.sign_in_access(cmd) is not None:
            button(actions, _("Sign in…"), lambda: leave(view, lambda: host.offer_sign_in(cmd)))

        def refresh():
            last[0], text = summary(host, cmd)
            status.set_label(text)
            terminal.get_child().set_label(_("Terminal") if last[0] else _("Start"))

        rows.append(refresh)

    for agent in agents:
        add(agent)
    if not agents:
        label(body, _("No matching agents are installed."))
    button(body, _("Context usage"), lambda: leave(view, lambda: context(host)))

    def refresh():
        for update in rows:
            update()
        return True

    refresh()
    timer = GLib.timeout_add_seconds(2, refresh)
    view.connect("closed", lambda *_: GLib.source_remove(timer))
    view.present(host.window)


def context(host):
    view, body = dialog(_("Context usage"))
    facts = host.inventory
    items = [("mcp", s.id, s) for s in facts.mcp] + [("skills", g.path, g) for g in facts.skill_sets]
    agents = {a.command: a.name for a in host.agent_list if a.installed}
    for kind, key, item in items:
        for cmd in item.agents:
            agents.setdefault(cmd, cmd)
    commands = list(agents) + [None]
    chooser = Gtk.DropDown.new_from_strings([*agents.values(), _("Saved without any agent")])
    body.append(chooser)
    label(body, _("Estimates use four UTF-8 bytes per token for names, descriptions and parameter names. "
                  "Skill folders may include more than this agent loads."), "am-agent-detail")
    report = column()
    body.append(report)
    generation = 0
    cache = {}  # Only estimates survive an agent switch. Never retain instructions.

    def inspect(kind, key, item):
        if kind == "mcp":
            current = next((s for s in host.inventory.mcp if s.id == key), None)
            if current is None or current.identity != item.identity:
                host.toast(_("Connection details unavailable. Refresh the map."), 4)
                return
            host.open_mcp_details(item.name, server_id=key)
        else:
            host.open_skills_details(key)

    def render(*_args):
        nonlocal generation
        generation += 1
        request = generation
        host.clear_box(report)
        cmd = commands[chooser.get_selected()]
        selected = [(kind, key, item) for kind, key, item in items
                    if (cmd in item.agents if cmd else not item.agents)]
        if not selected:
            label(report, _("No tools or skills connected. Use Discover to find one."))
            return
        total = label(report, _("Reading…"), "am-section-heading")
        results = []

        def batch():
            page = selected[len(results):len(results) + 12]

            def read():
                values = []
                for kind, key, item in page:
                    if request != generation:
                        return None
                    if (kind, key) not in cache:
                        measure = context_estimates.tools if kind == "mcp" else context_estimates.skills
                        cache[kind, key] = measure(item)
                    values.append(cache[kind, key])
                return values

            def done(values):
                if request != generation or not view.get_mapped():
                    return
                for row, value in zip(page, values or [context_estimates.Estimate()] * len(page)):
                    kind, key, item = row
                    results.append(value)
                    card = column(5)
                    card.add_css_class("am-model-card")
                    report.append(card)
                    label(card, clean_text(key, 240), "am-model-title")
                    text = _("Unknown") if value.tokens is None else f"≈ {value.tokens:,} " + _("tokens")
                    if value.partial:
                        text += " · " + _("Partial")
                    if value.instructions is not None:
                        text += f" · {value.instructions:,} B " + _("Instruction files")
                    label(card, text)
                    if value.names:
                        label(card, clean_text(", ".join(value.names), 300), "am-agent-detail")
                    button(card, _("Details"), lambda r=row: leave(view, lambda: inspect(*r)))
                known = [r.tokens for r in results if r.tokens is not None]
                text = f"≈ {sum(known):,} " + _("tokens") if known else _("Unknown")
                if len(results) < len(selected) or any(r.partial for r in results):
                    text += " · " + _("Partial")
                total.set_label(text)
                if len(results) < len(selected):
                    more = button(report, _("Show more"), lambda: (report.remove(more), batch()))

            run(read, done)

        batch()

    def cancel(*_args):
        nonlocal generation
        generation += 1

    view.connect("closed", cancel)
    chooser.connect("notify::selected", render)
    button(body, _("Discover"), lambda: leave(view, host.open_discover))
    view.present(host.window)
    render()
