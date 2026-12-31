"""Installing and removing an agent or a local LLM from its recipe (install_recipes), as a mixin of
ai_popup.AgentsMap: from its card on the Add-ons page and from its right-click menu on the map.

The dialog always shows the exact command (with Copy). When the app may start it, it runs in a
terminal window the user watches (sudo asks for the password there; the app never sees it), and the
app checks every few seconds whether it is in (or out) now. The app's own installers keep their
install page. Removing names the data folders that stay, with their size: they are never touched.

Sign in… (an agent's menu, an online provider's card) runs the agent's own sign-in the same way, or
takes an API key for it (signin.py).
"""

from __future__ import annotations

import threading
import time
import types
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

import agents
import ai_helper
import disk_usage
import harnesses
import install_ctl
import install_recipes
import inventory
import providers
from i18n import _

WATCH_EVERY = 3            # seconds
WATCH_FOR = 20 * 60        # give up after this


def reviewed_step(kind, key, ways, action, source):
    """Only offer a Pacman install from the current local index. No sync."""
    step = install_recipes.choose(ways, action, source)
    if kind == "agent" and action == "install" and step and step.kind == "package" and step.run:
        command = step.run[0]
        if command[:2] == ["sudo", "pacman"]:
            import ai_core
            import shutil
            pacman = shutil.which("pacman")
            if pacman and ai_core.read_bounded_output(
                    [pacman, "-Si", "--", command[-1]], max_bytes=65536, timeout=2)[1]:
                return step
            h = harnesses.get(key)
            return install_recipes.Step("manual", url=h.homepage if h else "",
                                        note="This package is missing from the local package index.")
    return step


class InstallDialog:
    def install_subject(self, kind: str, key: str):
        """(name, installed, source, ways, data) of an agent, a local LLM or a GPU package, or None."""
        if kind == "tool":
            import gpu_stack
            if key not in gpu_stack.PACKAGES:
                return None
            return gpu_stack.PACKAGES[key][0], False, "", gpu_stack.ways(key), ()
        if kind == "agent":
            h = harnesses.get(key)
            agent = next((a for a in self.agent_list if a.command == key), None)
            if h is None:
                return None
            return (agent.name if agent else h.full_name or h.name, bool(agent and agent.installed),
                    agent.source if agent else "", h.install, h.data)
        p = providers.get(key)
        rt = next((r for r in self.inventory.runtimes if r.key == key), None)
        if p is None or p.kind != "local":
            return None
        inst = install_ctl.INSTALLERS.get(key)
        own = inst is not None and inst.installed_folder() is not None
        installed = bool(rt and rt.installed)
        return p.name, installed, "own" if own else ("package" if installed else ""), p.install, p.data

    def offer_install(self, kind: str, key: str, action: str = "install"):
        if kind in ("agent", "runtime") and not self.rule_allows(
                {"uninstall": "remove"}.get(action, action), "agents" if kind == "agent" else "providers", key):
            return
        subject = self.install_subject(kind, key)
        if subject is None:
            return
        name, installed, source, ways, data = subject
        step = reviewed_step(kind, key, ways, action, source)
        if step is None:
            self.toast(_("AI Agents Map knows no way to change {0} here.").format(name), 6)
            return
        if step.installer:
            target = types.SimpleNamespace(key=key, name=name, installed=installed)
            self.open_install(target, {"uninstall": "uninstall", "update": "update"}.get(action, "install"))
            return
        remove = action == "uninstall"
        update = action == "update"
        if step.kind == "manual":
            body = _("Get {0} from its web page.").format(name) + (f"\n\n{step.note}" if step.note else "")
        elif step.run is None:
            body = _("AI Agents Map cannot run this itself. Run it in a terminal:")
        elif step.sudo:
            body = _("AI Agents Map runs this in a terminal window. It asks for your password there; AI Agents Map never "
                     "sees it.")
        else:
            body = _("AI Agents Map runs this in a terminal window, so you see every line.")
        heading = _("Remove {0}?") if remove else _("Update {0}?") if update else _("Install {0}?")
        dialog = Adw.AlertDialog(heading=heading.format(name), body=body)
        extra = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        text = "\n".join(step.commands) or step.url
        if text:
            view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=8, bottom_margin=8, left_margin=8)
            view.get_buffer().set_text(text)
            view.add_css_class("card")
            extra.append(view)
        if remove and data:
            stays = Gtk.Label(xalign=0, wrap=True, max_width_chars=1)
            stays.add_css_class("am-agent-detail")
            stays.set_label(_("What stays: {0}").format(", ".join(data)))
            extra.append(stays)
            self.measure_stays(stays, data)
        dialog.set_extra_child(extra)
        dialog.add_response("cancel", _("Cancel"))
        if text:
            dialog.add_response("copy", _("Copy command") if step.commands else _("Copy address"))
        if step.kind == "manual" and step.url:
            dialog.add_response("web", _("Open web page"))
        if step.run is not None:
            dialog.add_response("run", _("Remove in a terminal") if remove else
                                _("Update in a terminal") if update else _("Install in a terminal"))
            dialog.set_response_appearance("run", Adw.ResponseAppearance.DESTRUCTIVE if remove
                                           else Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("run")

        def answered(_d, response):
            if response == "run":
                if kind in ("agent", "runtime") and not self.rule_allows(
                        "remove" if remove else action, "agents" if kind == "agent" else "providers", key):
                    return
                current = self.install_subject(kind, key)
                if (not current or current[1:3] != (installed, source)
                        or reviewed_step(kind, key, current[3], action, current[2]) != step):
                    self.show_note("The installation plan changed. Review it again.")
                    return
            if response == "copy":
                Gdk.Display.get_default().get_clipboard().set(text)
                self.toast(_("Copied."), 3)
            elif response == "web":
                try:
                    Gio.AppInfo.launch_default_for_uri(step.url, None)
                except GLib.Error:
                    pass
            elif response == "run" and update:
                # Installed before and after: no change to wait for; the cards are looked at again
                # when the terminal ends (in the window), or on the next Refresh.
                if not self.run_in_window(step, kind, key, name, False, update=True):
                    if install_recipes.run(step):
                        self.toast(_("{0}: updating in a terminal. Refresh (F5) shows the new version.").format(name), 6)
                    else:
                        Gdk.Display.get_default().get_clipboard().set(text)
                        self.toast(_("No terminal could be opened; the command is copied."), 6)
            elif response == "run":
                if self.run_in_window(step, kind, key, name, remove):
                    self.watch_install(kind, key, name, not remove)
                elif install_recipes.run(step):
                    self.toast(_("{0}: running in a terminal. AI Agents Map looks again when it is done.").format(name), 6)
                    self.watch_install(kind, key, name, not remove)
                else:
                    Gdk.Display.get_default().get_clipboard().set(text)
                    self.toast(_("No terminal could be opened; the command is copied."), 6)
        dialog.connect("response", answered)
        dialog.present(self.window)

    @staticmethod
    def installs_in_window() -> bool:
        """Add-ons page › Run installs in the window's terminal (on unless switched off)."""
        import ai_core
        return ai_core.setting("installs_in_window") is not False

    def run_in_window(self, step, kind: str, key: str, name: str, remove: bool, update: bool = False) -> bool:
        """The step's commands in a terminal tab of the window (VTE), when that is on and VTE is
        there; sudo asks for the password in it. False: use a terminal window instead."""
        import shlex
        import terminal_pane
        if not self.installs_in_window() or terminal_pane.vte() is None or not step.run:
            return False
        done = _("Done. You can close this tab (Back).")
        failed = _("It did not work. You can close this tab (Back).")
        script = (" && ".join(shlex.join(c) for c in step.run) + f"; code=$?; echo; "
                  f"if [ $code = 0 ]; then echo {shlex.quote(done)}; else echo {shlex.quote(failed)}; fi; exit $code")
        title = (_("Remove {0}") if remove else _("Update {0}") if update else _("Install {0}")).format(name)

        def updated():
            import agent_updates
            agent_updates.forget()           # the update hints are looked up again
            self.collect()
            self.refresh_overview()
            self.refresh_map()
            self.refresh_setup()
        verb = "remove" if remove else "update" if update else "install"

        def fix(code):
            # An agent that can take a task looks at what went wrong, in a tab of its own.
            agent = self.task_agent()
            if agent is None:
                return
            prompt = (f"I tried to {verb} {name} on this Linux PC with this command, and it failed with exit "
                      f"code {code}:\n{' && '.join(shlex.join(c) for c in step.run)}\nFind out why and fix it, "
                      f"then {verb} {name}. Ask me before each step that changes the system.")
            self.toast(_("{0} did not work.").format(title), 12, _("Fix it with {0}…").format(
                ai_helper.name_of(agent)), lambda: self.do_with_agent(f"fix:{kind}:{key}", title, prompt, agent=agent))
        self.open_command_tab(f"install:{kind}:{key}", title, script, self.back_to_here(key),
                              on_end=updated if update else None, on_fail=fix)
        return True

    def task_agent(self) -> str | None:
        """The agent "Do it with …" starts: the one for AI checks when it can take a task."""
        found = ai_helper.task_agents({a.command for a in self.agent_list if a.installed})
        return found[0] if found else None

    @staticmethod
    def open_uri(url: str):
        try:
            Gio.AppInfo.launch_default_for_uri(url, None)
        except GLib.Error:
            pass

    def do_with_agent(self, tab: str, title: str, prompt: str, on_end=None, agent: str | None = None) -> bool:
        """The agent in a terminal tab of the window with `prompt` as its first message: it asks before
        each step itself, the user watches (without VTE: in a terminal window of its own). `agent`: the
        one a dialog named (it must still be able to take a task), else the one for AI checks."""
        if not self.rule_allows("start", "agents", agent or self.task_agent() or ""):
            return False
        import agent_guard
        import terminal_pane
        if agent is not None and agent not in ai_helper.task_agents({a.command for a in self.agent_list
                                                                     if a.installed}):
            self.toast(_("{0} cannot take a task now.").format(ai_helper.name_of(agent)), 6)
            return False
        agent = agent or self.task_agent()
        try:
            argv = ai_helper.task_argv(agent, prompt) if agent else None
        except agent_guard.Refused as error:
            self.toast(str(error), 10)
            return False
        if argv is None:
            self.toast(_("No agent here can take a task (Claude Code, Codex)."), 6)
            return False
        try:
            # The text the argv points to (never in argv itself): private, just before the session starts.
            ai_helper.write_task_prompt(prompt)
        except (OSError, ValueError) as error:
            self.toast(_("The task could not be handed over: {0}").format(error), 8)
            return False
        import agent_details
        import ai_protocol
        name = ai_helper.name_of(agent)
        ai_helper.record_task(tab.split(":", 1)[0], agent, title)       # Smart Check lists it
        try:
            model = agent_details.details_for(agent).model
        except Exception:
            model = ""
        entry = ai_protocol.Entry(title, "task", agent, model, argv)      # Smart Check › Protocol
        entry.look_up(tab.split(":", 1)[0], prompt, argv=argv)
        started = time.monotonic()
        if terminal_pane.vte() is None:
            import desktop
            if not desktop.open_terminal(argv, str(Path.home())):
                entry.end("failed", "no terminal", 0)
                self.toast(_("No terminal found (xdg-terminal-exec)"), 6)
                return False
            entry.end("started", _("in a terminal window of its own: its text is not kept here"), 0)
            return True

        def ended():
            pane = self.sessions.get(f"task:{tab}")
            code = getattr(pane, "exit_code", None)
            entry.end("ok" if not code else "failed", f"exit code {code}" if code else "",
                      time.monotonic() - started, transcript=pane.transcript() if pane is not None else "")
            if on_end is not None:
                on_end()
        self.open_command_tab(f"task:{tab}", f"{name} · {title}", "", self.back_to_here(), on_end=ended, argv=argv)
        return True

    def open_command_tab(self, tab: str, title: str, script: str, back, on_end=None, argv=None, on_fail=None):
        """A bash script (or argv: a program) in a terminal tab of the window; Back (or × on its tab)
        runs back(). on_end() runs once it has ended, on_fail(code) too when it failed. A tab of the
        same name still running is shown instead of starting another."""
        import terminal_pane
        old = self.sessions.pop(tab, None)
        if old is not None:
            if old.running:
                self.sessions[tab] = old
                self.show_terminal(tab)
                return
            self.right_stack.remove(old)
        subject = types.SimpleNamespace(name=title, command=tab)

        def state(pane):
            if not pane.running and pane.started and on_end is not None:
                GLib.idle_add(lambda: on_end() and False)
            if not pane.running and pane.started and on_fail is not None and pane.exit_code:
                GLib.idle_add(lambda code=pane.exit_code: on_fail(code) and False)
            GLib.idle_add(self.terminal_changed)
        pane = terminal_pane.TerminalPane(subject, str(Path.home()), self.theme.colors, on_back=back,
                                          on_state=state, argv=argv or ["bash", "-c", script])
        pane.back = back                  # closing its tab (×) leads there too
        self.sessions[tab] = pane
        self.right_stack.add_named(pane, f"term:{tab}")
        self.show_terminal(tab)

    def back_to_here(self, key: str = ""):
        """Back from a page opened now (an install terminal): to the page in view now, Setup or
        the Add-ons page (with the card, now up to date), else the map."""
        origin = self.page_name()

        def back():
            if origin == "addons" and hasattr(self, "open_addons"):
                # Not open_addons(): its Back must still lead where it led before, not to this tab.
                self.addons_stack.set_visible_child_name("list")
                self.show_page("addons")
                self.addons_select = key
                self.refresh_addons()
            elif origin == "setup":
                self.open_my_setup()
            elif origin == "smartcheck":
                self.show_smart_check_again()
            elif origin == "firstagent":
                self.open_first_agent()
            else:
                self.show_view("main", save=False)
        return back

    # --- signing an agent in (signin.py) ------------------------------------------------------------

    def sign_in_access(self, command: str):
        """The agent's Access when the app can start a sign-in or take a key for it, else None."""
        import agent_status
        access = agent_status.access_table().get(command)
        return access if access is not None and (access.logins or access.key is not None) else None

    def offer_sign_in(self, command: str):
        """Sign in…: the agent's own sign-ins (each in a terminal) and, where it reads one, an API key."""
        access = self.sign_in_access(command)
        agent = next((a for a in self.agent_list if a.command == command), None)
        if access is None or agent is None:
            return
        body = access.how + "\n\n" + _("The agent's own sign-in runs in a terminal here: your password stays "
                                        "between you and the agent.")
        dialog = Adw.AlertDialog(heading=_("Sign in to {0}").format(agent.name), body=body)
        dialog.add_response("cancel", _("Cancel"))
        for number, login in enumerate(access.logins):
            dialog.add_response(f"login{number}", login.label)
        if access.key is not None:
            dialog.add_response("key", _("API key…"))
        if access.logins:
            dialog.set_response_appearance("login0", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("login0")

        def answered(_d, response):
            if response.startswith("login"):
                self.run_sign_in(agent, access.logins[int(response[5:])])
            elif response == "key":
                self.ask_key(agent, access.key)
        dialog.connect("response", answered)
        dialog.present(self.window)

    def run_sign_in(self, agent, login):
        import shlex
        import shutil
        import terminal_pane
        if not login.argv or shutil.which(login.argv[0]) is None:
            self.toast(_("{0} was not found").format(login.argv[0] if login.argv else agent.name), 5)
            return

        def signed():
            self.after_sign_in(agent)
        if terminal_pane.vte() is None:
            import desktop
            if desktop.run_steps_in_terminal([list(login.argv)]):
                self.toast(_("{0}: the sign-in runs in a terminal window.").format(agent.name), 6)
            else:
                Gdk.Display.get_default().get_clipboard().set(shlex.join(login.argv))
                self.toast(_("No terminal could be opened; the command is copied."), 6)
            return
        note = f"echo {shlex.quote(login.note)}; echo; " if login.note else ""
        done = _("Done. You can close this tab (Back).")
        script = note + shlex.join(login.argv) + f"; echo; echo {shlex.quote(done)}"
        self.open_command_tab(f"signin:{agent.command}", _("Sign in to {0}").format(agent.name), script,
                              self.back_to_here(agent.command), on_end=signed)

    def after_sign_in(self, agent):
        """A sign-in ended: show it everywhere, and ask the desktop for the agent's usage again, since
        its record still tells the old sign-in (or none) and its plan."""
        import agent_details
        self.collect()
        self.refresh_overview()
        self.refresh_map()
        self.refresh_setup()

        def again():
            self.collect()
            self.refresh_overview()
            self.refresh_map()
            self.refresh_setup()
            if self.status_showing == ("agent", agent.command):
                self.open_agent_status(agent, refreshed=True)
            return False

        def work():
            if agent_details.refresh_usage(agent.command):
                GLib.idle_add(again)
        threading.Thread(target=work, daemon=True).start()

    def ask_key(self, agent, step):
        """The API key, in a password field; where it goes is said before it is saved."""
        import signin
        if step.stdin:
            where = _("{0} stores it itself ({1}).").format(agent.name, " ".join(step.stdin))
        else:
            where = _("Written to {0} as {1}, readable only by you.").format(step.env_file, step.var)
        dialog = Adw.AlertDialog(heading=_("API key for {0}").format(agent.name),
                                 body=where + " " + _("AI Agents Map does not keep it."))
        extra = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        rows.add_css_class("boxed-list")
        entry = Adw.PasswordEntryRow(title=step.var)
        rows.append(entry)
        extra.append(rows)
        if step.url:
            extra.append(Gtk.LinkButton(uri=step.url, label=_("Get a key"), halign=Gtk.Align.START))
        self.guard_text_fields_in(extra)        # paste only through the bounded read
        dialog.set_extra_child(extra)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("save", _("Save"))
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_response_enabled("save", False)
        entry.connect("changed", lambda e: dialog.set_response_enabled("save", signin.valid_key(e.get_text().strip())))

        def answered(_d, response):
            key = entry.get_text()
            entry.set_text("")
            if response != "save":
                return

            def work():
                try:
                    return signin.save_key(step, key)
                except (OSError, ValueError) as error:
                    return False, type(error).__name__

            def done(result):
                ok, message = result
                if ok:
                    self.toast(_("{0}: the API key is set up.").format(agent.name), 5)
                    self.after_sign_in(agent)
                else:
                    self.toast(_("{0} did not take the key: {1}").format(agent.name, message or "?"), 8)
                return False
            threading.Thread(target=lambda: GLib.idle_add(done, work()), daemon=True).start()
        dialog.connect("response", answered)
        dialog.present(self.window)

    def measure_stays(self, label, data):
        """The data folders' sizes, measured in the background (bounded like Help › Disk space)."""
        def work():
            seen, out = set(), []
            stop = time.monotonic() + 8
            for path in data:
                place = disk_usage.Place("data", Path.home() / path[2:])
                disk_usage._walk(place, seen, stop)
                if not place.missing:
                    out.append(f"{path} ({self.size_label(place.size)})")
            return out

        def done(found):
            if found and label.get_parent() is not None:
                label.set_label(_("What stays: {0}").format(", ".join(found)))
            return False
        threading.Thread(target=lambda: GLib.idle_add(done, work()), daemon=True).start()

    @staticmethod
    def size_label(n: int) -> str:
        for size, unit in ((1e12, "TB"), (1e9, "GB"), (1e6, "MB")):
            if n >= size:
                return f"{n / size:.1f} {unit}"
        return f"{max(0, n) // 1000} kB"

    def is_installed_now(self, kind: str, key: str) -> bool:
        if kind == "agent":
            return agents.detect(key)[0]
        if kind == "tool":
            import gpu_stack
            return key in gpu_stack.PACKAGES and bool(gpu_stack.package_version(gpu_stack.PACKAGES[key][1]))
        p = providers.get(key)
        try:
            return bool(p and p.detect and p.detect(inventory.own_processes()).installed)
        except Exception:
            return False

    def watch_install(self, kind: str, key: str, name: str, want: bool):
        """Look again every few seconds until it is in (want=True) or out; then refresh everything."""
        until = time.monotonic() + WATCH_FOR

        def tick():
            if self.is_installed_now(kind, key) == want:
                if kind == "tool":
                    self.gpu_software_done = False      # the GPU card's software line again
                self.collect()
                self.refresh_overview()
                self.refresh_map()
                if hasattr(self, "refresh_addons") and self.page_name() == "addons":
                    self.refresh_addons()
                self.refresh_setup()
                self.toast((_("{0} is installed.") if want else _("{0} is removed.")).format(name), 5)
                return False
            return time.monotonic() < until

        GLib.timeout_add_seconds(WATCH_EVERY, tick)
