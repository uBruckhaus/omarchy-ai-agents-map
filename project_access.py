"""Project access (Maprisma task 104; Maprisma's features/project_access.dart): what a plan needs,
what a team's access allows, and the steps a run left undone. Pure functions, GTK-free; the
project center calls them with its profile snapshot."""

from __future__ import annotations

import re

# The access levels a team member can have (adapter_data.PROJECT_ACCESS), and what an adapter
# declares per level (project-commands-push is project-commands with the project's Allow push).
# Under Option A (Omarchy Plugin Marketplace), project-autonomous is the highest tier in the plugin;
# Level 4 (full-unrestricted / host-wide YOLO) lives in Maprisma Desktop.
PROJECT_ACCESS = ("read-only", "project-edit", "project-commands", "project-autonomous")
CAPABILITY_LEVELS = (*PROJECT_ACCESS, "project-commands-push")
CAPABILITIES = ("edit", "shell", "network", "outside_project", "git_commit", "git_push")

ESCALATION_POLICIES = ("ask", "auto_in_project", "skip_and_report")

ACCESS_LEVEL_META = {
    "read-only": {
        "level": 0,
        "plain_label": "Look & Advise",
        "tech_label": "Read only",
        "summary": "Reads files and writes plans or reviews. Changes nothing and runs no commands.",
        "for_whom": "Best for exploring a folder, summarizing documents, planning, or code review.",
    },
    "project-edit": {
        "level": 1,
        "plain_label": "Edit Files Safely",
        "tech_label": "Project edit",
        "summary": "Reads and edits files inside the project folder only. No terminal commands.",
        "for_whom": "Best for writing docs, notes, websites, or edits you want to test yourself.",
    },
    "project-commands": {
        "level": 2,
        "plain_label": "Build & Test (Supervised)",
        "tech_label": "Edit + safe commands",
        "summary": "Edits files and runs curated build, test, and git commit commands; pauses on anything else.",
        "for_whom": "Best for everyday coding when you are nearby to approve unexpected commands.",
    },
    "project-autonomous": {
        "level": 3,
        "plain_label": "Work Independently in Project",
        "tech_label": "Project autonomous",
        "summary": "Unattended inside a workspace-write OS sandbox (writes stay in the project folder; network stays off unless Allow push is enabled; host reads outside the project remain possible).",
        "for_whom": "Best for longer independent jobs in an isolated Git worktree with time & budget caps.",
    },
}

AGENT_ENFORCEMENT = {
    "codex": {"kind": "os-sandbox", "label": "OS sandbox",
              "detail": "Kernel-enforced workspace-write sandbox; blocks writes outside the project and blocks network unless enabled."},
    "claude": {"kind": "tool-allowlist", "label": "Tool allowlist",
               "detail": "CLI restricts allowed tools and command patterns; pair with an isolated Git worktree for long runs."},
    "agy": {"kind": "tool-allowlist", "label": "Sandbox + allowlist",
            "detail": "Runs in its terminal sandbox with a curated command allowlist; allowed install commands can write outside the project (excluded from autonomous CLI mode)."},
    "gemini": {"kind": "os-sandbox", "label": "OS sandbox",
               "detail": "Supports sandboxed execution and policy rules; verify installed CLI flags before unattended runs."},
    "copilot": {"kind": "tool-allowlist", "label": "Tool allowlist",
                "detail": "Tool-level allow/deny rules; shell path checks are heuristic (no OS sandbox)."},
    "opencode": {"kind": "tool-allowlist", "label": "Rule broker",
                 "detail": "Ordered permission rules act as an approval broker, not an OS sandbox."},
    "pi": {"kind": "unfenced-host", "label": "Tool list only",
           "detail": "No built-in sandbox or approval prompts; its enabled tools are its permissions."},
    "goose": {"kind": "unfenced-host", "label": "Unfenced host",
              "detail": "Developer extension runs with your user rights; keep it read-only or inside a worktree."},
    "cursor-agent": {"kind": "tool-allowlist", "label": "CLI mode",
                     "detail": "Mode-gated CLI execution; verify confinement for unattended work."},
}


def agent_enforcement(command: str) -> dict:
    """Return honest enforcement metadata for an agent command."""
    return dict(AGENT_ENFORCEMENT.get(str(command or "").strip().lower(), {
        "kind": "unfenced-host",
        "label": "Host rights",
        "detail": "Runs with your normal user permissions; use an isolated Git worktree and guardrails.",
    }))


def recommend_project_setup(goal_kind: str, hardware: dict | None = None,
                            installed_agents: list[str] | None = None,
                            local_servers: list[str] | None = None,
                            local_agents: list[str] | None = None) -> dict:
    """Dual-audience Project Setup Advisor (newcomers + developers).

    Given what the user wants to do (`research`, `edit_files`, `code_feature`, `long_job`,
    `private_local`), detected PC hardware (`vram_gb`, `ram_gb`, `gpu_name`), installed agents,
    detected local LLM servers, and locally-configured agents, returns plain-English + technical
    setup recommendations.
    """
    hw = hardware or {}
    vram = float(hw.get("vram_gb") or 0.0)
    ram = float(hw.get("ram_gb") or 0.0)
    gpu_name = str(hw.get("gpu_name") or "").strip()
    agents = [str(a).strip().lower() for a in (installed_agents or []) if a]
    servers = [str(s).strip().lower() for s in (local_servers or []) if s]
    verified_local = [str(a).strip().lower() for a in (local_agents or []) if a]

    if vram >= 48 or (vram == 0 and ram >= 64):
        hw_tier = "local_workstation"
        hw_verdict = "Workstation-class memory — great for fully local multi-agent teams."
        local_tip = (
            "Use llama.cpp (with flash attention + q8_0 KV-cache + prompt caching) or Ollama with a 30B–70B+ "
            "coding/reasoning model for planning and a fast 14B–30B model for edits."
        )
    elif vram >= 20:
        hw_tier = "local_sweet_spot"
        hw_verdict = "Sweet spot for local AI — strong enough for fully local coding & writing."
        local_tip = (
            "Run a 4-bit 30B-class model (e.g. Qwen-Coder 30B or Devstral Small) on llama.cpp with KV-cache "
            "quantization and prompt caching so repeated agent steps stay fast."
        )
    elif vram >= 8:
        hw_tier = "hybrid"
        hw_verdict = "Great for hybrid AI — local models for fast work, cloud agents for big plans."
        local_tip = (
            "Run a 7B–14B 4-bit model locally via llama.cpp or Ollama (keep prompt caching on) for quick edits "
            "and offline tasks, paired with a cloud agent for architecture and review."
        )
    else:
        hw_tier = "cloud_first"
        hw_verdict = "Best with cloud agents (or tiny 3B–7B local models for short offline notes)."
        local_tip = (
            "With under 8 GB VRAM, use a cloud coding agent (Claude, Codex, Antigravity, Gemini) for multi-step "
            "projects, and reserve small local models for quick private Q&A."
        )

    preferred_runtime = "llama.cpp" if "llamacpp" in servers else (
        "Ollama" if "ollama" in servers else ("LM Studio" if "lmstudio" in servers else "llama.cpp or Ollama")
    )

    presets = {
        "research": {
            "access": "read-only", "use_worktree": False, "timeout_minutes": 20, "budget_usd": 1.00,
            "escalation_policy": "ask",
            "title_hint": "Understand & summarize this folder",
            "plain_what": "Reads files and answers questions or drafts a plan — changes nothing.",
        },
        "edit_files": {
            "access": "project-edit", "use_worktree": True, "timeout_minutes": 30, "budget_usd": 2.00,
            "escalation_policy": "ask",
            "title_hint": "Edit documents or project files",
            "plain_what": "Edits files safely inside your folder (no terminal commands, no internet).",
        },
        "code_feature": {
            "access": "project-commands", "use_worktree": True, "timeout_minutes": 45, "budget_usd": 4.00,
            "escalation_policy": "ask",
            "title_hint": "Fix a bug or add a feature",
            "plain_what": "Plans, edits in an isolated Git copy, and runs tests before you review & merge.",
        },
        "long_job": {
            "access": "project-autonomous", "use_worktree": True, "timeout_minutes": 180, "budget_usd": 10.00,
            "escalation_policy": "auto_in_project",
            "title_hint": "Long independent build or refactor",
            "plain_what": "Works independently in an isolated Git copy inside a workspace-write OS sandbox (writes stay in the project folder; network off unless Allow push is enabled; host reads outside the project remain possible) with time & spend caps.",
        },
        "private_local": {
            "access": "project-commands" if hw_tier in ("local_sweet_spot", "local_workstation") else "project-edit",
            "use_worktree": True, "timeout_minutes": 60, "budget_usd": None,
            "escalation_policy": "skip_and_report",
            "title_hint": "100% private offline project",
            "plain_what": f"Stays completely on your PC using {preferred_runtime} — nothing is sent to the cloud.",
        },
    }
    chosen = dict(presets.get(goal_kind, presets["code_feature"]))

    # Match installed agents to Planner / Builder / Reviewer roles
    cloud_order = ["claude", "codex", "agy", "gemini", "copilot"]
    # CLI profiles whose managed command runner enforces an OS workspace sandbox
    # (no outside_project writes). Keep in sync with adapters/*.toml cli_sandbox_enforced.
    sandboxed_autonomous = ("codex",)
    if goal_kind == "private_local":
        # Never recommend a cloud-only agent for a promised 100% offline project.
        pool = list(verified_local)
    elif goal_kind == "long_job":
        sandboxed = [a for a in sandboxed_autonomous if a in agents]
        others = [a for a in cloud_order if a in agents and a not in sandboxed] + [
            a for a in agents if a not in sandboxed and a not in cloud_order
        ]
        if sandboxed:
            pool = sandboxed + others
        else:
            # No installed agent enforces an OS filesystem sandbox for unattended CLI runs:
            # disable unattended autonomous mode and present Build & Test (curated allowlist) instead.
            pool = others
            chosen["access"] = "project-commands"
            chosen["escalation_policy"] = "skip_and_report"
            chosen["plain_what"] = (
                "No installed agent enforces an OS filesystem sandbox for unattended runs — "
                "using Build & Test mode (curated command allowlist; other commands are denied "
                "and reported in Left Undone) in an isolated Git copy."
            )
    else:
        pool = [a for a in cloud_order if a in agents] or list(agents)

    team: list[dict] = []
    if pool:
        builder = pool[0]
        reviewer = pool[1] if len(pool) > 1 else pool[0]
        if chosen["access"] == "read-only":
            team.append({"agent": builder, "role": "lead", "access": "read-only"})
        else:
            team.append({"agent": builder, "role": "lead", "access": chosen["access"]})
            if len(pool) > 1 and goal_kind in ("code_feature", "long_job"):
                team.append({"agent": reviewer, "role": "reviewer", "access": "read-only"})

    meta = ACCESS_LEVEL_META[chosen["access"]]
    return {
        "goal_kind": goal_kind if goal_kind in presets else "code_feature",
        "recommended_access": chosen["access"],
        "access_meta": meta,
        "use_worktree": chosen["use_worktree"],
        "timeout_minutes": chosen["timeout_minutes"],
        "budget_usd": chosen["budget_usd"],
        "escalation_policy": chosen["escalation_policy"],
        "hardware_tier": hw_tier,
        "gpu_name": gpu_name,
        "vram_gb": round(vram, 1),
        "ram_gb": round(ram, 1),
        "hardware_verdict": hw_verdict,
        "preferred_runtime": preferred_runtime,
        "local_llm_strategy": local_tip,
        "suggested_team": team,
        "plain_what": chosen["plain_what"],
        "title_hint": chosen["title_hint"],
    }

# The needs a plan can list, in display order, and the capability each one takes.
PROJECT_NEEDS = ("edit", "build", "test", "install", "commit", "push", "network")
NEED_CAPABILITY = {
    "edit": "edit",
    "build": "shell",
    "test": "shell",
    "install": "outside_project",
    "commit": "git_commit",
    "push": "git_push",
    "network": "network",
}

# "None", "nothing", "n/a" (any case, with a final period) mean an empty block.
_EMPTY_WORDS = {"none", "nothing", "n/a", "na", "-", "all done", "nothing left"}
_MARK = re.compile(r"^([-*•]|\d+[.)])\s*")

_KEYWORDS = {
    "edit": re.compile(r"\b(edit|change|modify|implement|add|fix|write|update|refactor|rename|remove)\b"),
    # Commands and phrases only: "build" and "make" alone are ordinary words ("build a feature",
    # "make it bold") and would ask for shell access.
    "build": re.compile(r"\b(compile|cargo build|flutter build|npm run build|make (build|install)|meson|ninja|cmake"
                        r"|makepkg|build (it|the (app|apps|project|package)))\b"),
    "test": re.compile(r"\b(cargo test|cargo clippy|clippy|flutter test|npm test|pytest|unittest|test-changed"
                       r"|run (the )?tests?|tests? pass)\b"),
    "install": re.compile(r"\binstall(s|ed|ing)?\b|install\.sh|\bpkexec\b"),
    "commit": re.compile(r"\bcommit(s|ted|ting)?\b"),
    "push": re.compile(r"\bpush(es|ed|ing)?\b"),
    "network": re.compile(r"\b(download|curl|wget|npm install|pip install)\b"),
}


def project_capabilities(project: dict) -> dict:
    """What an adapter's [project] table declares it can do per access level, every fact present:
    a level or fact it does not declare is False; project-commands exists only with run_commands,
    the push level only with run_commands_push (falling back to project-commands' facts)."""
    declared = project.get("capabilities") if isinstance(project.get("capabilities"), dict) else {}

    def level(name: str, fallback: str | None = None) -> dict:
        facts = declared.get(name)
        if not isinstance(facts, dict) and fallback is not None:
            facts = declared.get(fallback)
        facts = facts if isinstance(facts, dict) else {}
        return {fact: facts.get(fact) is True for fact in CAPABILITIES}

    levels = {"read-only": level("read-only"), "project-edit": level("project-edit")}
    if project.get("run_commands") is not None:
        levels["project-commands"] = level("project-commands")
        if (project.get("cli_sandbox_enforced") is True
                and levels["project-commands"].get("outside_project") is not True):
            levels["project-autonomous"] = level("project-autonomous", "project-commands")
    if project.get("run_commands_push") is not None:
        levels["project-commands-push"] = level("project-commands-push", "project-commands")
    return levels


def last_fenced_block(text: str, name: str) -> str | None:
    """The text of the last fenced block named `name` (```name ... ```), or None."""
    pattern = re.compile(r"^[ \t]*```[ \t]*" + re.escape(name) + r"[ \t]*\r?\n([\s\S]*?)^[ \t]*```",
                         re.MULTILINE | re.IGNORECASE)
    matches = list(pattern.finditer(text or ""))
    return matches[-1].group(1) if matches else None


def block_items(block: str, separators: str = "\n") -> list:
    """The lines of a block: one item per line (or per separator), list marks removed; the words
    for "nothing" (any case) are no item."""
    items = []
    for line in re.split(f"[{re.escape(separators)}]", block):
        item = _MARK.sub("", line.strip(), count=1).strip()
        if item and re.sub(r"[().!]", "", item.lower()).strip() not in _EMPTY_WORDS:
            items.append(item)
    return items


def plan_needs(plan: str, brief: str) -> tuple:
    """(needs, source) of carrying out `plan`: the plan's last fenced `needs` block wins (source
    "plan"); without one, words of the plan and `brief` ("keywords"); nothing to read: ([], "none")."""
    block = last_fenced_block(plan, "needs")
    if block is not None:
        named = {item.lower() for item in block_items(block, "\n,")}
        return [need for need in PROJECT_NEEDS if need in named], "plan"
    text = f"{plan}\n{brief}".lower()
    if not text.strip():
        return [], "none"
    return [need for need in PROJECT_NEEDS if _KEYWORDS[need].search(text)], "keywords"


def access_gaps(needs, members, allow_push: bool) -> list:
    """The needs no executing member covers at its level, each with the lowest level that would
    (`suggest_access`, None when no agent of the team can), the agents that would, and whether only
    Allow push makes it possible. members: [{agent, level, modes, capabilities{level: {fact: bool}}}]."""
    def covers(member: dict, level: str, need: str) -> bool:
        return ((member.get("capabilities") or {}).get(level) or {}).get(NEED_CAPABILITY[need]) is True

    gaps = []
    for need in needs:
        if any(covers(member, member["level"], need) for member in members):
            continue
        # The lowest level first; Allow push only when nothing else does.
        tries = [("project-edit", False), ("project-commands", allow_push)]
        if not allow_push:
            tries.append(("project-commands", True))
        for level, push in tries:
            able = []
            for member in members:
                if level not in (member.get("modes") or []):
                    continue
                at = "project-commands-push" if push and "project-commands-push" in (member.get("capabilities") or {}) \
                    else level
                if covers(member, at, need) and member["agent"] not in able:
                    able.append(member["agent"])
            if able:
                gaps.append({"need": need, "members": able, "suggest_access": level,
                             "needs_allow_push": push and not allow_push})
                break
        else:
            gaps.append({"need": need, "members": [], "suggest_access": None, "needs_allow_push": False})
    return gaps


def not_done_items(output: str, limit: int = 20) -> list:
    """The steps an agent says it left undone: its answer's last fenced `not_done` block, at most
    `limit` lines of at most 300 characters."""
    block = last_fenced_block(output, "not_done")
    if block is None:
        return []
    return [item if len(item) <= 300 else item[:299] + "…" for item in block_items(block)[:limit]]


def capability_text(facts: dict) -> str:
    """How an execution prompt names a level's capabilities."""
    def yes(fact: str) -> str:
        return "yes" if facts.get(fact) is True else "no"
    return (f"edit files: {yes('edit')}; run commands: {yes('shell')}; network: {yes('network')}; "
            f"install outside the project: {yes('outside_project')}; git commit: {yes('git_commit')}; "
            f"git push: {yes('git_push')}")
