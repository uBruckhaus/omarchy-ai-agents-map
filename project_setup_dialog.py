"""Dual-audience Guided Project Setup Helper ("What do you want to do?").

Serves both newcomers/non-developers (plain everyday language, automatic PC/VRAM check,
safe defaults, zero jargon) and experienced developers (expandable technical policy,
local LLM runtime tips, honest per-agent enforcement badges).
"""

from __future__ import annotations

import os
from gi.repository import Adw, Gtk

import ai_core
import project_access
import project_parts as parts
from i18n import _

_GOALS = (
    ("research", "system-search-symbolic", "Understand or research a folder",
     "Read files, summarize docs, or plan work without changing anything."),
    ("edit_files", "document-edit-symbolic", "Write, organize, or edit files",
     "Draft docs, update notes, or edit code safely inside your folder (no commands)."),
    ("code_feature", "applications-engineering-symbolic", "Fix a bug or add a feature",
     "Plans the change, works in a safe Git copy, and runs tests before you review."),
    ("long_job", "media-playback-start-symbolic", "Long independent job / big refactor",
     "Works on its own for hours in a safe copy with time & spend limits."),
    ("private_local", "security-high-symbolic", "Private / 100% offline work",
     "Uses only local AI on your PC (llama.cpp / Ollama / LM Studio) — nothing sent to the cloud."),
)


def detect_hardware(host=None) -> dict:
    """Best-effort, fast, read-only GPU VRAM & system RAM detection."""
    ram_gb = 0.0
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    ram_gb = int(line.split()[1]) / (1024 * 1024)
                    break
    except (OSError, ValueError):
        pass

    vram_gb = 0.0
    gpu_name = ""
    try:
        import gpu_usage
        runtimes = list(getattr(getattr(host, "inventory", None), "runtimes", ()) or ())
        snap = gpu_usage.snapshot(runtimes) if hasattr(gpu_usage, "snapshot") else None
        if snap is not None:
            vram_bytes = getattr(snap, "vram_total", 0) or (snap.get("vram_total", 0) if isinstance(snap, dict) else 0)
            if vram_bytes:
                vram_gb = float(vram_bytes) / (1024.0 ** 3)
            gpu_name = str(getattr(snap, "gpu_name", "") or getattr(snap, "name", "")
                           or (snap.get("gpu_name", "") if isinstance(snap, dict) else "")).strip()
    except Exception:
        pass
    return {"vram_gb": round(vram_gb, 1), "ram_gb": round(ram_gb, 1), "gpu_name": gpu_name}


def open_setup_dialog(host, ctrl, initial_goal: str = "code_feature"):
    """Open the Guided Project Setup dialog attached to `host.window`."""
    hw = detect_hardware(host)
    installed_agents = [str(p.get("id")) for p in (ctrl.profiles or ()) if p.get("installed") and p.get("id")]
    local_agents = [str(p.get("id")) for p in (ctrl.profiles or ())
                    if p.get("installed") and p.get("id") and (p.get("local_providers") or ())]
    local_servers = [str(getattr(r, "id", "") or getattr(r, "name", "")).lower()
                     for r in (getattr(getattr(host, "inventory", None), "runtimes", ()) or ())]

    state = {"goal": initial_goal, "rec": None}

    dialog = Adw.Dialog()
    dialog.set_title(_("Guided Project Setup"))
    dialog.set_content_width(640)
    dialog.set_content_height(620)

    toolbar = Adw.ToolbarView()
    header = Adw.HeaderBar()
    toolbar.add_top_bar(header)

    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=ai_core.GAP)
    outer.set_margin_top(12)
    outer.set_margin_bottom(14)
    outer.set_margin_start(16)
    outer.set_margin_end(16)

    outer.append(parts.label(_("Step 1 · What do you want to do?"), ("am-section-heading",)))
    outer.append(parts.label(
        _("Pick a goal in plain language. We check your PC and installed AI to suggest the safest, fastest setup."),
        ("am-project-small", "am-project-dim"), wrap=True))

    goals_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    goal_buttons: dict[str, Gtk.ToggleButton] = {}
    first_btn = None

    summary_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    summary_box.add_css_class("am-help-card")

    def render_recommendation():
        rec = project_access.recommend_project_setup(
            state["goal"], hardware=hw, installed_agents=installed_agents,
            local_servers=local_servers, local_agents=local_agents,
        )
        state["rec"] = rec
        parts.clear(summary_box)

        # Hardware & Local AI Strategy
        hw_line = (
            f"{rec['gpu_name']} ({rec['vram_gb']:.0f} GB VRAM) · {rec['ram_gb']:.0f} GB RAM"
            if rec["gpu_name"] and rec["vram_gb"] > 0 else
            (f"{rec['vram_gb']:.0f} GB VRAM · {rec['ram_gb']:.0f} GB RAM" if rec["vram_gb"] > 0
             else f"{rec['ram_gb']:.0f} GB RAM")
        )
        summary_box.append(parts.label(_("Step 2 · Your PC & Local AI Strategy"), ("am-section-heading",)))
        summary_box.append(parts.label(f"{hw_line} — {_(rec['hardware_verdict'])}", wrap=True))
        summary_box.append(parts.label(_(rec["local_llm_strategy"]), ("am-project-small", "am-project-dim"), wrap=True))

        # Plain-English Safety & Team Summary
        summary_box.append(Gtk.Separator())
        summary_box.append(parts.label(_("Step 3 · Plain-English Safety Summary"), ("am-section-heading",)))
        meta = rec["access_meta"]
        summary_box.append(parts.label(
            f"{_('Safety level')}: {_(meta['plain_label'])} ({_(meta['tech_label'])}) — {_(rec['plain_what'])}",
            wrap=True))
        copy_note = _("Safe isolated Git copy (your main files stay untouched until you approve)") \
            if rec["use_worktree"] else _("Reads your folder directly (no changes)")
        budget_part = f" · ${_budget:.2f} max" if (_budget := rec["budget_usd"]) is not None else ""
        summary_box.append(parts.label(
            f"{copy_note} · {rec['timeout_minutes']} min{budget_part}",
            ("am-project-small", "am-project-dim"), wrap=True))

        if rec["suggested_team"]:
            team_parts = []
            for m in rec["suggested_team"]:
                enf = project_access.agent_enforcement(m["agent"])
                team_parts.append(f"{m['agent']} ({m['role']} · {enf['label']})")
            summary_box.append(parts.label(f"{_('Suggested team')}: " + " → ".join(team_parts),
                                           ("am-project-small",), wrap=True))
        else:
            msg = (
                _("No agent is connected to a local LLM yet — connect an agent to Ollama / llama.cpp on the AI Map first for guaranteed 100% offline work.")
                if rec["goal_kind"] == "private_local" else
                _("No coding agent installed yet — you can still create the draft and install one from Setup.")
            )
            summary_box.append(parts.label(msg, ("am-project-small", "am-project-dim"), wrap=True))

        # Expandable Technical Details for power users
        exp = Gtk.Expander(label=_("Technical details & Full Machine Access"))
        tech = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        tech.set_margin_top(6)
        tech.append(parts.label(
            f"access={rec['recommended_access']} · acp_escalation={rec['escalation_policy']} · "
            f"worktree={'on' if rec['use_worktree'] else 'off'} · runtime={rec['preferred_runtime']}",
            ("monospace", "am-project-small"), wrap=True))
        tech.append(parts.label(
            _("Unattended autonomous mode (project-autonomous) is only enabled for agents with an OS-enforced "
              "workspace sandbox (such as Codex workspace-write). Agents without OS filesystem isolation "
              "(such as Claude Code or Copilot) stay in Build & Test mode (curated command allowlist; "
              "other commands are denied and reported in Left Undone; interactive approval applies on ACP). "
              "Need Level 4 Full Machine Access? That is available in Maprisma Desktop."),
            ("am-project-small", "am-project-dim"), wrap=True))
        exp.set_child(tech)
        summary_box.append(exp)

    for code, icon_name, title, desc in _GOALS:
        btn = Gtk.ToggleButton()
        btn.add_css_class("am-choice")
        if first_btn is None:
            first_btn = btn
        else:
            btn.set_group(first_btn)
        row = Gtk.Box(spacing=10)
        row.append(parts.icon(icon_name, 18))
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        words.append(parts.label(_(title)))
        words.append(parts.label(_(desc), ("am-project-small", "am-project-dim"), wrap=True))
        row.append(words)
        btn.set_child(row)
        btn.set_active(code == initial_goal)

        def _on_toggled(b, c=code):
            if b.get_active():
                state["goal"] = c
                render_recommendation()

        btn.connect("toggled", _on_toggled)
        goal_buttons[code] = btn
        goals_box.append(btn)

    outer.append(goals_box)
    outer.append(summary_box)
    render_recommendation()

    scroller = Gtk.ScrolledWindow(vexpand=True)
    scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroller.set_child(outer)
    toolbar.set_content(scroller)

    footer = Gtk.Box(spacing=8, halign=Gtk.Align.END)
    footer.set_margin_top(8)
    footer.set_margin_bottom(10)
    footer.set_margin_start(16)
    footer.set_margin_end(16)
    cancel_btn = Gtk.Button(label=_("Cancel"))
    cancel_btn.connect("clicked", lambda *_a: dialog.close())
    use_btn = Gtk.Button(label=_("Use this setup"))
    use_btn.add_css_class("am-primary")

    def _apply(*_a):
        rec = state.get("rec")
        dialog.close()
        if rec:
            ctrl.open_guided_draft(rec)

    use_btn.connect("clicked", _apply)
    footer.append(cancel_btn)
    footer.append(use_btn)
    toolbar.add_bottom_bar(footer)

    dialog.set_child(toolbar)
    parent = getattr(host, "window", None)
    dialog.present(parent)
    return dialog
