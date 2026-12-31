"""Native Details controls. Tests run only after a separate review."""
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import threading
from types import SimpleNamespace

from gi.repository import Adw, GLib, Gtk

import install_ctl
import llm_engine
import provider_trials as checks
import setup_service as service
import terminal_pane


class SetupDetails:
    def setup_dialog(self, title, text, buttons=(), *, select=()):
        dialog = Adw.AlertDialog(heading=title, body=text, body_use_markup=False, heading_use_markup=False)
        dialog.add_response("close", "Cancel" if buttons else "Close")
        dialog.set_close_response("close")
        dialog.set_default_response("close")
        if select:
            choice = Gtk.DropDown.new_from_strings(list(select))
            dialog.set_extra_child(choice)
        for index, (label, _) in enumerate(buttons):
            dialog.add_response(str(index), label)

        def answer(_dialog, response):
            if response == "close":
                return
            try:
                callback = buttons[int(response)][1]
                if select:
                    callback(select[choice.get_selected()])
                else:
                    callback()
            except (OSError, ValueError, RuntimeError) as error:
                self.show_note(str(error)[:500])

        dialog.connect("response", answer)
        dialog.present(self.window)
        return dialog

    def setup_job(self, title, work, done):
        if getattr(self, "_setup_busy", False):
            self.toast("Another check is still running.", 4)
            return
        self._setup_busy = True
        cancel = threading.Event()
        dialog = Adw.AlertDialog(heading=title, body="Checking…")
        dialog.add_response("stop", "Stop")
        dialog.set_close_response("stop")
        dialog.connect("response", lambda *_: cancel.set())
        dialog.present(self.window)

        def finish(result):
            self._setup_busy = False
            self._setup_active = None
            if cancel.is_set():
                return False
            dialog.force_close()
            try:
                if isinstance(result, Exception):
                    raise result
                done(result)
            except Exception as error:
                self.show_note(str(error)[:500])
            return False

        def run():
            try:
                result = work(cancel)
            except Exception as error:
                result = error
            GLib.idle_add(finish, result)

        thread = threading.Thread(target=run, daemon=True)
        self._setup_active = (cancel, thread)
        thread.start()

    def stop_setup_job(self):
        active = getattr(self, "_setup_active", None)
        if active:
            cancel, thread = active
            cancel.set()
            thread.join(timeout=8)

    def setup_buttons(self, box, buttons):
        row = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=False, min_children_per_line=1,
                          max_children_per_line=4, column_spacing=6, row_spacing=6, halign=Gtk.Align.START)
        for title, action in buttons:
            row.append(self.action_button(title, on_click=action))
        box.append(row)

    def maintenance_buttons(self, item, kind):
        agent = kind == "agent"
        key = item.command if agent else item.key
        category = "agents" if agent else "providers"
        inst = install_ctl.installer(key)
        target = SimpleNamespace(key=key, name=item.name, installed=item.installed)
        if not item.installed:
            return [("Install…", lambda: self.offer_install(kind, key))]
        if inst and inst.can_install and type(inst).install is install_ctl.Installer.install and inst.installed_folder():
            def review(repair):
                if self.rule_allows("update", category, key):
                    self.open_install(target, "update", repair=repair)
            return [("Repair…", lambda: review(True)), ("Update…", lambda: review(False))]
        if agent and item.source == "mise":
            return [("Repair…", lambda: self.mise_review(item, True)), ("Update…", lambda: self.mise_review(item, False))]
        return [("Maintenance…", lambda: self.setup_dialog(item.name, "Use the original installer or package manager "
                 "to repair or update this program. AI Agents Map cannot verify a managed replacement."))]

    def mise_review(self, item, repair):
        import desktop
        try:
            plan = checks.mise_plan(item.command, repair)
        except (OSError, ValueError, RuntimeError) as error:
            self.show_note(str(error))
            return

        def apply():
            if self.rule_allows("update", "agents", item.command):
                if checks.mise_plan(item.command, repair) != plan:
                    raise ValueError("The installed program changed. Review it again.")
                if not desktop.run_in_terminal(plan[0], {"MISE_DATA_DIR": plan[4]}):
                    raise ValueError("Cannot open a terminal.")
        self.setup_dialog(("Repair " if repair else "Update ") + item.name,
                          f"{plan[1]}\n\n{shlex.join(plan[0])}", [("Run in terminal", apply)])

    def agent_setup_controls(self, body, agent, info):
        buttons = self.maintenance_buttons(agent, "agent")
        if agent.installed:
            buttons.insert(0, ("Diagnostics", lambda: self.setup_dialog(
                agent.name, checks.diagnostics(agent, info, self.inventory.runtimes))))
            if agent.command in checks.ONLINE | checks.SCENARIO:
                buttons.insert(1, ("Tuning", lambda: self.agent_tuning(agent)))
            if agent.command in checks.LOCAL_CLI:
                buttons.append(("Start with Ollama…", lambda: self.ollama_picker(agent)))
        if agent.command in checks.DESKTOP_AGENTS:
            buttons.append(("Desktop apps", self.desktop_picker))
        self.setup_buttons(body, buttons)

    def desktop_picker(self):
        names = {name: key for key, (name, _, _) in checks.CLIENTS.items()}
        self.setup_dialog("Desktop apps", "Choose an app or its website. Desktop sign-in is separate from the CLI.",
                          [("Continue", lambda name: self.desktop_review(names[name]))], select=list(names))

    def desktop_review(self, key):
        name, _, url = checks.CLIENTS[key]
        path, actual = checks.desktop_entry(key)
        item = checks.APP_RULES.get(key, actual)

        def launch(web):
            if not self.rule_allows("start", "agents", key):
                return
            if not web:
                if not self.rule_allows("start", "agents", item):
                    return
                if not path or checks.desktop_entry(key) != (path, actual):
                    raise ValueError("The desktop launcher changed.")
            subprocess.Popen(["/usr/bin/gio", "open" if web else "launch", url if web else str(path)],
                             cwd=Path.home(), env=dict(os.environ, PATH="/usr/bin:/usr/local/bin"),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)

        buttons = [("Open website", lambda: launch(True))]
        if path:
            buttons.insert(0, ("Open app", lambda: launch(False)))
        detail = "Choose Codex inside ChatGPT." if key != actual else ("Installed" if path else "No system launcher found.")
        self.setup_dialog(name, detail + "\n" + url, buttons)

    def agent_tuning(self, agent):
        choices = {rt.name: rt for rt in self.inventory.runtimes if agent.command in rt.active_agents}
        if agent.command in checks.ONLINE:
            choices["Agent default"] = None
        if not choices:
            self.setup_dialog(agent.name, "Choose one active local model in Connections. Diagnostics shows the current setup.")
            return

        def choose(name):
            rt = choices[name]
            if rt is None:
                self.setup_dialog(agent.name, "One question using your agent’s account and default model. "
                                  "This can use quota. No saved reasoning or scenario history changes.",
                                  [("Review test", lambda level: self.trial_review(agent, level.lower()))],
                                  select=["Quick", "Normal", "Deep"])
            else:
                self.setup_paths(rt, agent.command)
        self.setup_dialog("Tuning", "Choose a connection.", [("Continue", choose)], select=list(choices))

    def trial_review(self, agent, level):
        trial = checks.Trial(agent.command, level, checks.trial_command(agent.command, level))
        def run():
            if self.rule_allows("start", "agents", agent.command):
                self.setup_job("One question", trial.run, lambda answer: self.setup_dialog(agent.name, answer))
        self.setup_dialog(f"{agent.name} · {level.title()}", "This uses your account and may cost money.\n\n"
                          + shlex.join(trial.preview[0]) + "\n\n" + checks.first_agent.TEST_PROMPT, [("Send test", run)])

    def runtime_setup_controls(self, body, rt):
        buttons = self.maintenance_buttons(rt, "runtime")
        if rt.installed:
            buttons.insert(0, ("Diagnostics", lambda: self.setup_paths(rt)))
            buttons.insert(1, ("Tuning", lambda: self.provider_tuning(rt)))
        self.setup_buttons(body, buttons)

    def setup_paths(self, rt, agent=None):
        params = {"key": rt.key}
        if agent:
            params["agent"] = agent

        def show(result):
            lines = []
            available = []
            for row in result.get("paths", []):
                label = f"{row.get('agent', '?')} · {row.get('model') or 'Choose a model'}"
                lines.append(label + "\nUsable context " + str(row.get("usable_ctx") or "unknown")
                             + " · Limit " + str(row.get("limiting") or "unknown"))
                if row.get("benchmark") and row.get("model"):
                    available.append((label, row))
            if not available:
                lines.append("No unique testable model. Check the active connection and loaded model.")
            def choose(label):
                row = next(r for name, r in available if name == label)
                self.scenario_menu(dict(key=rt.key, agent=row["agent"], model=row["model"]))
            self.setup_dialog(rt.name, "\n\n".join(lines[:10]), [("Scenarios", choose)] if available else [],
                              select=[label for label, _ in available])
        self.setup_job("Diagnostics", lambda stop: service.request("models.setup", params, stop), show)

    def scenario_menu(self, params):
        goals = {"Balanced": "balanced", "Fast replies": "fast", "Coding": "coding", "Three document sizes": "long_context",
                 "Several agents": "several_agents", "Quiet": "quiet"}
        if params["agent"] in checks.FOLLOW_UP:
            goals["Follow-up replies"] = "session"
        self.setup_dialog("Local scenarios", f"{params['agent']} · {params['key']} · {params['model']}",
                          [("History", lambda _: self.scenario_history(params)),
                           ("Review test", lambda goal: self.measure_review("models.benchmark", dict(params, goal=goals[goal])))],
                          select=list(goals))

    def scenario_history(self, params):
        def show(result):
            rows, ids = [], []
            for entry in result["entries"]:
                for run in entry["runs"]:
                    ids.append(run["id"])
                    rows.append(f"{entry['goal']} · {'current' if run['current'] else 'earlier setup'}\n"
                                + checks.scores(run["result"]))
            def reset():
                def remove():
                    self.setup_job("Removing results", lambda stop: service.request(
                        "models.scenario_delete", dict(params, ids=ids), stop),
                        lambda result: self.toast("Results removed." if result["deleted"] else "History changed. Review it again.", 5))
                self.setup_dialog("Reset history?", f"Remove {len(ids)} results for this setup only?", [("Remove", remove)])
            self.setup_dialog("Scenario history", "\n\n".join(rows) or "No tests saved for this setup.",
                              [("Reset…", reset)] if ids else [])
        self.setup_job("History", lambda stop: service.request("models.scenarios", params, stop), show)

    def provider_tuning(self, rt):
        buttons = []
        if llm_engine.of(rt).config:
            buttons.append(("Advanced", lambda *_: self.open_provider_config(rt)))
        if rt.models:
            def measure(model):
                if rt.key == checks.BENCH_SERVER:
                    self.measure_review("models.tune", dict(key=rt.key, models=[model], goal="balanced"))
                else:
                    self.measure_review("models.measure", dict(key=rt.key, model=model, profile="balanced"))
            buttons.append(("Review test", measure))
        self.setup_dialog(rt.name, "Choose a model to measure. Advanced opens the existing settings review.",
                          buttons, select=list(rt.models))

    def measure_review(self, method, params):
        agent, key = params.get("agent"), params["key"]
        model = params.get("model") or params["models"][0]
        goal = params.get("goal", "balanced")
        def run():
            if agent and not self.rule_allows("start", "agents", agent):
                return
            if not self.rule_allows("start", "providers", key):
                return
            if self.rule_allows("start", "models", model, agent or ""):
                self.setup_job("Local test", lambda stop: service.request(method, params, stop),
                               lambda result: self.setup_dialog(model, checks.scores(result) +
                                   "\n\nSettings are unchanged. Review smaller values in Advanced."))
        self.setup_dialog("Run a local test?", f"{agent or key} · {model} · {goal}\n\n"
                          "This uses your CPU or GPU and may load a model. Agent tests use synthetic tasks in an "
                          "isolated profile. Results are saved locally for this setup.", [("Run test", run)])

    def ollama_picker(self, agent):
        command = agent.command
        def models(stop):
            return service.request("agents.ollama_models", {"command": command}, stop)

        def offer(result):
            if not result.get("running") or not result.get("models"):
                self.setup_dialog("Local Ollama models", "No eligible local model. Use an Ollama server owned by your account "
                                  "at 127.0.0.1:11434 and an installed local model.")
                return
            folder = self.agent_folder()
            def start(model):
                def verify(stop):
                    fresh = models(stop)
                    if not fresh.get("running") or model not in fresh.get("models", []):
                        raise ValueError("The server or model changed. Choose again.")
                    return model
                self.setup_job("Checking Ollama", verify, lambda choice: self.local_terminal(agent, folder, choice))

            self.setup_dialog(f"Start {agent.name} with Ollama?", f"Temporary profile. The agent can access {folder}. "
                              "A local model may load. Normal Start is unchanged.", [("Start session", start)],
                              select=result["models"])
        self.setup_job("Local models", models, offer)

    def local_terminal(self, agent, folder, model):
        if not (self.rule_allows("start", "agents", agent.command)
                and self.rule_allows("start", "providers", checks.LOCAL_SERVER)
                and self.rule_allows("start", "models", model, agent.command)):
            return
        if terminal_pane.vte() is None or self.agent_folder() != folder:
            raise ValueError("Check the project folder and VTE terminal support before starting.")
        key = f"ollama:{agent.command}"
        if key in self.sessions:
            if self.sessions[key].running:
                raise ValueError("Close the existing local session first.")
            self.close_terminal(key)
        profile = tempfile.TemporaryDirectory(prefix="local-agent-", ignore_cleanup_errors=True)
        try:
            argv, env = checks.local_session(agent.command, model, Path(profile.name))
            local = SimpleNamespace(command=key, name=f"{agent.name} · Ollama")
            def cleanup(pane):
                if pane.stopping:
                    return True
                profile.cleanup()
                return False

            def changed(pane):
                if not pane.running and cleanup(pane):
                    GLib.timeout_add(300, cleanup, pane)
                GLib.idle_add(self.terminal_changed)
            pane = terminal_pane.TerminalPane(local, folder, self.theme.colors, argv=argv, isolated_env=env,
                                               on_back=lambda: self.show_view("main", save=False), on_state=changed)
        except Exception:
            profile.cleanup()
            raise
        self.sessions[key] = pane
        self.right_stack.add_named(pane, f"term:{key}")
        self.show_terminal(key)
