"""Small keyboard-accessible views over the map's current snapshot."""
from gi.repository import Adw, GLib, Gtk, Pango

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
    if getattr(view, "_leaving", False):
        return
    view._leaving = True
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

    import local_replay
    button(body, _("Compare local models"), lambda: leave(view, lambda: replay(host)))
    for key, (title, _args) in local_replay.COMPANIONS.items():
        if local_replay.program(key):
            button(body, title, lambda k=key: local_replay.launch(k) or host.toast(_("Unavailable"), 4))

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
            if not any(group is item for group in host.inventory.skill_sets):
                host.toast(_("Connection details unavailable. Refresh the map."), 4)
                return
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


def replay(host):
    """Keep the text editable until Review. Only the immutable review can start inference."""
    import local_replay
    from threading import Event
    view, body = dialog(_("Compare local models"))
    cancel = Event()
    view.connect("closed", lambda *_: cancel.set())
    view.connect("unmap", lambda *_: cancel.set())
    runtimes = tuple(host.inventory.runtimes)
    label(body, _("Looking for loaded models…"))
    view.present(host.window)

    def form(options):
        if cancel.is_set():
            return
        host.clear_box(body)
        label(body, _("Select 2–6 loaded models. Only the text you review will be sent."))
        if not options or len(options) < 2:
            label(body, _("Load at least two models in Ollama, LM Studio or llama.cpp."))
            return
        checks = []
        for target in options:
            check = Gtk.CheckButton()
            check.set_child(Gtk.Label(label=target.title(), wrap=True, hexpand=True, xalign=0,
                                      wrap_mode=Pango.WrapMode.WORD_CHAR))
            body.append(check)
            checks.append((check, target))
        label(body, _("Task text"))
        entry = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False)
        host.guard_text_field(entry)
        entry.update_property([Gtk.AccessibleProperty.LABEL], [_("Task text")])
        body.append(Gtk.ScrolledWindow(child=entry, min_content_height=120, hscrollbar_policy=Gtk.PolicyType.NEVER))
        hint = label(body, _("Enter up to 4096 UTF-16 units."))
        buf = entry.get_buffer()

        def review():
            text = buf.get_text(*buf.get_bounds(), True) if buf.get_char_count() <= 4096 else ""
            selected = tuple(t for check, t in checks if check.get_active())
            if not local_replay.valid_text(text, 4096) or not 2 <= len(selected) <= 6:
                hint.set_label(_("Check the text and select 2–6 models."))
                return
            confirm = Adw.AlertDialog(heading=_("Send this text?"),
                                      body=_("A local server can store or forward your text. Remove secrets first."))
            details = column(8)
            for target in selected:
                label(details, target.title())
            message = label(details, text)
            message.set_selectable(True)
            confirm.set_extra_child(Gtk.ScrolledWindow(child=details, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                                       min_content_height=140, max_content_height=280,
                                                       propagate_natural_height=True))
            confirm.add_response("cancel", _("Cancel"))
            confirm.add_response("send", _("Send"))
            confirm.set_default_response("cancel")
            confirm.set_close_response("cancel")

            def send(_dialog, response):
                if response != "send" or cancel.is_set():
                    return
                host.clear_box(body)
                label(body, _("Comparing answers…"))
                button(body, _("Cancel"), stop)
                run(lambda: local_replay.compare(text, selected, cancel), lambda rows: results(rows, selected))
            confirm.connect("response", send)
            confirm.present(view)

        button(body, _("Review"), review, True)

    def stop():
        cancel.set()
        view.close()

    def results(rows, selected):
        if cancel.is_set():
            return
        host.clear_box(body)
        if not rows or len(rows) < len(selected):
            label(body, _("Model selection changed or unavailable. Review again."))
        for target, answer, elapsed, cost in rows or ():
            card = column(6)
            card.add_css_class("am-model-card")
            body.append(card)
            label(card, target.title(), "am-model-title")
            if answer is None:
                label(card, _("No valid answer."))
                continue
            price = _("Cost unavailable") if cost is None else _("Reported cost") + f" · ${cost:.5f}"
            label(card, f"{elapsed:.2f} s · {price}")
            label(card, answer).set_selectable(True)
        button(body, _("Close"), view.close)
    run(lambda: local_replay.choices(runtimes, cancel), form)
