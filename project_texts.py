"""AI Project Center pages: the words, symbols and small rules the Projects board, the Phases view,
the project page and the message box share (Maprisma's project_board.dart, project_page_parts.dart,
project_messages.dart, project_access.dart and ai_project_center.dart, tasks 082, 088-096, 104). GTK-free, so the rules can be
tested without a display; the pages (projects_page.py, project_detail_page.py, project_phases_page.py,
project_messages_view.py) build their widgets from these."""

from __future__ import annotations

import datetime as dt
import re

from i18n import _

# The board's filters, in the core's bucket order (project_stage.BUCKETS): code, label, symbol.
FILTERS = (
    ("running", "Running", "media-playback-start-symbolic"),
    ("attention", "Attention", "dialog-error-symbolic"),
    ("needs_you", "Needs you", "avatar-default-symbolic"),
    ("ready", "Ready", "object-select-symbolic"),
    ("drafts", "Drafts", "document-edit-symbolic"),
    ("finished", "Agents finished", "flag-symbolic"),
)
ALL_ICON = "view-app-grid-symbolic"

# The board's two views (task 090).
VIEWS = (("cards", "Cards", "view-grid-symbolic"), ("phases", "Phases", "view-columns-symbolic"))

# A project's importance (task 095): a mark; it never moves a card.
IMPORTANCES = (("high", "High", "go-up-symbolic"), ("medium", "Medium", "value-decrease-symbolic"),
               ("low", "Low", "go-down-symbolic"))
IMPORTANCE_ICON = "view-sort-descending-symbolic"

# The stage rail's stops, as the core names them (project_stage.STAGES).
STAGES = (("goal", "Goal"), ("plan", "Plan"), ("approval", "Approval"), ("ready", "Ready"), ("run", "Run"),
          ("finished", "Agents finished"))

# The project page's tabs, in Maprisma's order (index = the tab number the page keeps).
TABS = ("Goal", "Plan", "Team", "Activity", "Setup")
TAB_GOAL, TAB_PLAN, TAB_TEAM, TAB_ACTIVITY, TAB_SETUP = range(5)

ACTIVE_STATUSES = frozenset({"planning", "running", "reviewing", "pausing"})
# The statuses in which a message is accepted (Send now not while pausing; task 096).
MESSAGE_STATUSES = ACTIVE_STATUSES

_ACTIVITIES = {
    "stopping": "Stopping", "setting_up_team": "Setting up team", "planning": "Planning",
    "awaiting_permission": "Permission needed",
    "reviewing_plan": "Reviewing plan", "reviewing": "Reviewing", "running": "Running", "paused": "Paused",
    "interrupted": "Interrupted", "failed": "Failed", "needs_review": "Needs your review",
    "awaiting_acceptance": "Awaiting acceptance",
    "approve_again": "Approve again", "approved_blocked": "Approved · blocked",
    "ready_to_run": "Approved, ready to run", "agents_finished": "Agents finished",
}

_ISSUES = {
    "folder_missing": "The folder is missing", "folder_changed": "The folder has changed",
    "no_lead": "No lead agent", "empty_goal": "No goal yet", "agent_unavailable": "An agent is not available",
    "profile_invalid": "An agent profile cannot start", "runtime_stopped": "A local runtime is stopped",
    "model_unavailable": "A model is not available", "provider_unavailable": "A provider is not available",
    "runtime_required": "A model needs its local runtime",
    "acp_settings_unsupported": "ACP does not support model, runtime, subagent, or budget overrides here",
}

_STATUSES = {
    "planning": "Planning", "running": "Running", "reviewing": "Reviewing", "pausing": "Pausing",
    "awaiting_review": "Needs review", "awaiting_acceptance": "Awaiting acceptance",
    "paused": "Paused", "interrupted": "Interrupted",
    "completed": "Completed", "failed": "Failed", "ready": "Ready",
}

_FAILURES = (
    (("project_changed",), "This project changed. Reload it before saving."),
    (("project_unknown",), "The project could not be found."),
    (("project_already_running",), "This project is already running."),
    (("project_plan_not_approved",), "Review and approve this plan before running."),
    (("project_folder_unavailable", "project_folder_changed"), "The working folder is unavailable or changed."),
    (("project_folder_busy",), "Another project is working in this folder."),
    (("project_lead_required",), "Choose exactly one lead agent."),
    (("project_brief_required",), "Enter a title, goal and existing folder."),
    (("project_agent_unavailable",), "A selected agent is unavailable."),
    (("project_setup_agent_omitted", "project_setup_runtime_omitted", "project_setup_exclusion_unexplained"),
     "The proposed setup omitted a requested agent or runtime. Revise the request or review the exclusions."),
    (("project_setup_invalid", "project_setup_proposal_unknown"),
     "The AI setup proposal could not be validated. Review the helper output and try again."),
    (("project_setup_model_unknown",), "A selected model or runtime is unavailable."),
    (("project_setup_helper_unavailable",), "No setup helper is available."),
    (("project_model_unavailable", "project_runtime_unavailable", "project_runtime_invalid",
      "project_model_unsupported", "project_runtime_model_unavailable", "project_provider_unsupported",
      "project_runtime_required"), "A selected model or runtime is unavailable."),
    (("project_access_unsupported",), "Choose a supported access mode before saving."),
    (("project_access_gaps",),
     "This team can't do every planned step with its access. Change its access, or leave these steps to you."),
    (("project_review_changes_first",), "Review existing changes before changing this setup."),
    (("project_still_pausing", "project_processes_still_running"),
     "Some agent processes are still stopping. Try again shortly."),
    (("project_setup_agent_failed",), "Team setup ended without a proposal. The project is unchanged."),
    (("project_not_running",), "The project is not running now. Your message was not sent."),
    (("project_message_empty",), "Write a message first."),
    (("project_message_too_long",),
     "The message is too long (at most 4096 bytes). Shorten it or send it in parts."),
    (("project_message_invalid",),
     "The message could not be sent: it contains characters that are not allowed."),
    (("project_messages_full",),
     "Too many messages are waiting. Remove one or wait until the next assignment takes them."),
    (("project_message_unknown",), "This message is no longer there."),
    (("project_message_delivered",), "This message was already given to an agent."),
    (("project_launch_withdrawn",), "Another action on this project came first."),
    (("project_not_started",), "The new agent did not start."),
    (("project_message_pending",),
     "This message is already in the prompt of an agent that is starting. It will be delivered there."),
    (("project_prompt_too_large",),
     "The prompt for the next agent would be too large. Shorten the goal, the plan or the waiting messages."),
    (("project_not_paused",), "The agent at work could not be paused."),
    (("project_capacity",), "Too many projects are running now. Continue when one has finished."),
    (("project_center_closed",), "The Project Center is closing."),
    (("project_message_not_continued",), "The project could not continue at once."),
    (("project_limit",), "There are 64 projects already. Delete one before you create another."),
    (("project_center_busy",), "Another AI Agents Map already holds the project list."),
    (("project_store_unavailable", "project_store_full", "project_store_corrupt"),
     "The saved project store is unavailable. Check the saved state before continuing."),
    (("project_git_unavailable", "project_git_dirty_base", "project_git_branch_changed",
      "project_git_discard_head_moved", "project_git_discard_dirty_base", "project_git_unsafe_filters"),
     "The project folder is not ready for this Git action."),
    (("project_git_conflict",), "Merging the isolated worktree hit conflicts. Resolve them or keep working in the worktree."),
    (("project_git_empty",), "There are no changes to commit or merge."),
    (("project_git_failed",), "The Git command failed."),
    (("project_timeout",), "The assignment reached its time limit."),
    (("project_not_awaiting_acceptance",), "This project is not awaiting acceptance."),
    (("project_permission_unknown",), "This permission request is no longer active."),
    (("project_acp_settings_unsupported",), "ACP does not support the chosen model, runtime, subagent, or budget settings."),
)
_FAILURE_BY_CODE = {code: text for codes, text in _FAILURES for code in codes}
FAILED = "The project operation failed."

CONTINUE_QUESTION = ("Continue from saved handoff?",
                     "Review existing changes and output first. This starts a new agent session with the saved "
                     "handoff; incomplete actions may already have changed files.",
                     "I reviewed the existing changes")
SEND_NOW_QUESTION = ("Interrupt current step and send now?",
                     "This pauses the running agent, saves a handoff, and immediately continues with your message. "
                     "Incomplete actions may already have changed files.",
                     "Interrupt and send now")
DISCARD_CHANGES_QUESTION = ("Discard uncommitted changes?",
                            "This resets modified files and removes untracked files in the working folder.",
                            "Discard changes")
DISCARD_WORKTREE_QUESTION = ("Discard isolated worktree?",
                             "This removes the temporary worktree directory and deletes its unmerged branch.",
                             "Discard worktree")
ACCEPT_QUESTION = ("Accept project result?",
                   "Mark this project run as completed.",
                   "Accept result")

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")


def strip_ansi(text: str) -> str:
    """Strip ANSI terminal escape sequences from displayed agent output."""
    return _ANSI_ESCAPE_RE.sub("", text or "")
DELETE_QUESTION = ("Delete saved project?", "The saved project will be removed. Its working folder is kept.",
                   "Delete")
DELETE_WORKTREE_QUESTION = ("Delete saved project and worktree?",
                            "The saved project and its unmerged isolated Git worktree will be removed. Its main working folder is kept.",
                            "Delete project and worktree")
# Skip planning (Maprisma task 099): the plan becomes this note, approved, and the run starts.
SKIP_QUESTION = ("Skip planning?",
                 "The agents work directly from the goal, without a plan. This approves the team, working "
                 "folder and permissions and starts the run.", "Skip planning and run")
SKIPPED_PLAN = ("No separate plan: work directly from the goal. Inspect the project first, keep the changes to "
                "what the goal asks, and report what you did and checked.")
APPROVE_QUESTION = ("Approve this plan?",
                    "Review the plan, team, working folder and permissions before approving. Approval applies "
                    "to this saved plan version.", "Approve plan")


def activity(code) -> str:
    return _(_ACTIVITIES.get(code, "Draft"))


def second_line(code) -> str | None:
    """The card's second line (what is required next), or None."""
    if code == "check_changes_first":
        return _("Check the changes first")
    if code == "approve_again":
        return _("Approve again")
    return None


def issue(code) -> str:
    return _(_ISSUES.get(code, "Cannot start as it is"))


def status(code) -> str:
    return _(_STATUSES.get(code, "Draft"))


def stage_index(code) -> int:
    return next((i for i, (stage, _label) in enumerate(STAGES) if stage == code), -1)


def stage_label(code) -> str:
    index = stage_index(code)
    return _(STAGES[index][1]) if index >= 0 else ""


def bucket_icon(code) -> str:
    return next((icon for bucket, _label, icon in FILTERS if bucket == code), FILTERS[4][2])


def importance_of(code):
    """(code, label, icon) of a card's mark; None without one (an older store)."""
    return next((entry for entry in IMPORTANCES if entry[0] == code), None)


def role(code, planning: bool = False) -> str:
    """A member's role; an implementer works as a contributor while planning."""
    if code == "implementer" and planning:
        return _("Contributor")
    return _({"lead": "Lead agent", "implementer": "Implementer", "contributor": "Contributor",
              "reviewer": "Reviewer", "setup": "Setup helper"}.get(code, "Agent"))


def failure(error) -> str:
    """A refusal as the user reads it (Maprisma's _failure); a rule's refusal keeps its own words."""
    code = getattr(error, "code", None)
    if code == "rule_refused":
        message = str(error)
        return message if message and message != code else _("Settings › Rules do not allow this.")
    if code == "invalid":
        return _(FAILED)
    return _(_FAILURE_BY_CODE.get(code, FAILED)) if isinstance(code, str) else _(FAILED)


def failure_code(code: str) -> str:
    return failure(_Code(code))


class _Code(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def message_failure(error) -> str:
    """A refused message (task 096): what it means for the message, else as every other refusal."""
    code = getattr(error, "code", None)
    if code == "project_changed":
        return _("The project moved on to another run. Look at it again, then send your message.")
    if code == "project_store_full":
        return _("The project store is full: your message was not saved. The running work goes on.")
    return failure(error)


def waits(reason) -> str:
    """"Could not continue at once: why. It waits." (the answer and the message_waiting event alike)."""
    if reason in ("project_changed", "project_launch_withdrawn"):
        why = _("Another action on this project came first.")
    elif isinstance(reason, str) and reason:
        why = failure_code(reason)
    else:
        why = _("The project could not continue at once.")
    return _("The agent could not continue at once: {0} Your message waits for the next assignment.").format(why)


def not_continued(reason, message) -> str:
    """Why Send now did not continue at once, said for what became of the message."""
    if reason == "project_message_unknown" or message is None:
        return _("Your message was removed meanwhile, so the project did not continue with it.")
    if reason == "project_message_delivered" or (isinstance(message, dict) and message.get("state") == "delivered"):
        return _("Your message was already given to an agent meanwhile. The project did not continue a second time.")
    return waits(reason)


_CODE = re.compile(r"^project_[a-z_]+$")
_WAITING = re.compile(r"^The agent could not continue at once \(([a-z_]+)\)\. "
                      r"Your message waits for the next assignment\.$")


def event_text(event: dict) -> str:
    """An event as the user reads it: the core's English text, its machine codes in words."""
    text = str(event.get("text") or "")
    kind = event.get("type")
    roles = r"(lead|implementer|reviewer|setup|contributor)"
    if kind == "assignment":
        match = re.match(rf"^(.*): {roles}$", text)
        if match:
            return _("{0}: {1}").format(match.group(1), role(match.group(2)))
    if kind == "assignment_done":
        match = re.match(rf"^{roles} ended successfully\.$", text)
        if match:
            return _("{0} ended successfully.").format(role(match.group(1)))
    if kind == "message_delivered":
        match = re.match(rf"^Your message was given to (.*): {roles}\.$", text)
        if match:
            return _("Your message was given to {0}: {1}.").format(match.group(1), role(match.group(2)))
        match = re.match(rf"^(\d+) messages were given to (.*): {roles}\.$", text)
        if match:
            return _("{0} messages were given to {1}: {2}.").format(match.group(1), match.group(2),
                                                                    role(match.group(3)))
    if kind == "message_waiting":
        match = _WAITING.match(text)
        if match:
            return waits(match.group(1))
    if kind == "continue_failed" and _CODE.match(text):
        return _("The new session did not start: {0} The project is paused; check the changes, "
                 "then continue.").format(failure_code(text))
    if kind in ("setup_failed", "failed") and _CODE.match(text):
        return failure_code(text)
    return _(text)


def when(at, now: dt.datetime | None = None) -> str:
    """An ISO time as a short local time: today the time, earlier the date."""
    if not isinstance(at, str) or not at:
        return ""
    try:
        moment = dt.datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return ""
    now = now or dt.datetime.now().astimezone()
    if moment.date() == now.date():
        return moment.strftime("%H:%M")
    return moment.strftime("%d %b").lstrip("0")


def event_line(event) -> str:
    if not isinstance(event, dict):
        return ""
    text, at = event_text(event), when(event.get("at"))
    return f"{at} · {text}" if at else text


def short_path(path: str) -> str:
    parts = [p for p in str(path or "").split("/") if p]
    return path if len(parts) <= 2 else "…/" + "/".join(parts[-2:])


def initials(name: str) -> str:
    return "".join(word[0].upper() for word in str(name or "").split()[:2])


def names_agent(project: dict, command: str | None) -> bool:
    """Whether a board card's planning or execution names the agent `command` (None: every card)."""
    if command is None:
        return True
    return any(isinstance(m, dict) and m.get("agent") == command
               for phase in ("planning", "execution") for m in project.get(phase) or [])


def issue_fix(issue_: dict, map_fix: bool = True) -> str:
    """Where an issue is fixed (task 092): "map" only with a box to go to and a shell that can go
    there, else the project's "goal" or "team" tab."""
    fix, node = issue_.get("fix"), issue_.get("node")
    if fix == "map" and map_fix and isinstance(node, str) and node:
        return "map"
    return "goal" if fix == "goal" else "team"


def issue_fix_label(fix: str) -> str:
    return _({"map": "Fix on map", "goal": "Go to Goal"}.get(fix, "Go to Team"))


def collect_issues(project: dict) -> list:
    """The project's issues and every assignment's, each code and box once (the project page's list)."""
    seen, found = set(), []
    members = [m for phase in ("planning", "execution") for m in project.get(phase) or [] if isinstance(m, dict)]
    for item in list(project.get("issues") or []) + [i for m in members for i in m.get("issues") or []]:
        if isinstance(item, dict):
            key = (item.get("code"), item.get("node") or "")
            if key not in seen:
                seen.add(key)
                found.append(item)
    return found


def deletable(project: dict) -> bool:
    """The card's trash symbol (task 094): not while agents work, set up its team or stop."""
    return (project.get("status") not in ACTIVE_STATUSES and project.get("activity") != "setting_up_team"
            and project.get("processes_stopping") is not True)


def pause_label(project: dict) -> str | None:
    """The card's Pause (an assignment or the team setup runs) or Retry pause (stopping could not be
    confirmed); None when neither applies."""
    status_ = project.get("status")
    if status_ == "pausing":
        return _("Retry pause")
    active = project.get("active") if isinstance(project.get("active"), dict) else {}
    if (active.get("state") == "active" or project.get("activity") == "setting_up_team") \
            and project.get("processes_stopping") is not True:
        return _("Pause")
    return None


def team_nodes(project: dict, limit: int = 4):
    """The card's team strip: (shown [(member, state)], more). Execution (planning before a plan
    exists), at most `limit` members; the active, stopping, stopped or next one always among them; the
    team setup's helper first while a team is set up."""
    active = project.get("active") if isinstance(project.get("active"), dict) else None
    phase = (active or {}).get("phase") or ("planning" if project.get("stage") in ("goal", "plan") else "execution")
    setup = project.get("phase") == "setup" and isinstance(project.get("setup_agent"), dict)
    own = project.get(phase) or []
    members = own if own else project.get("execution" if phase == "planning" else "planning") or []
    team = []
    if setup:
        helper = project["setup_agent"]
        team.append({"agent": helper.get("agent"), "name": helper.get("name"), "role": "setup", "issues": []})
    team += [m for m in members if isinstance(m, dict)]
    if not team:
        return [], 0
    if setup:
        position = 0
        state = {"setting_up_team": "active", "stopping": "stopping", "paused": "stopped",
                 "interrupted": "stopped", "failed": "stopped"}.get(project.get("activity"))
    else:
        raw = active.get("position") if active and active.get("phase") == phase else None
        position = raw if type(raw) is int and 0 <= raw < len(team) else None
        state = active.get("state") if active else None
    indices = list(range(min(limit, len(team))))
    if position is not None and position not in indices:
        indices = indices[:limit - 1] + [position]
    shown = [(team[i], state if i == position else None) for i in indices]
    return shown, len(team) - len(shown)


def member_config(member: dict) -> str:
    """A team node's configuration: an explicit model, runtime or provider, else Agent default."""
    for key in ("model", "runtime", "provider"):
        value = member.get(key)
        if isinstance(value, str) and value:
            return value
    return _("Agent default")


def graph_config(member: dict) -> tuple[str, bool]:
    """The Team graph's target box: (text, explicit). Only an explicit runtime/provider is drawn as a
    target (never a guessed provider), with an explicit model beside it."""
    def text(value):
        return value if isinstance(value, str) and value else None
    target = " · ".join(t for t in (text(member.get("runtime")), text(member.get("provider"))) if t)
    parts = [target or _("Agent default")] + ([text(member.get("model"))] if text(member.get("model")) else [])
    return " · ".join(parts), bool(target)


def state_text(state) -> str | None:
    return {"active": _("Working"), "stopping": _("Stopping"), "stopped": _("Stopped"),
            "next": _("Next")}.get(state)


def state_icon(state) -> str | None:
    return {"active": "media-playback-start-symbolic", "stopping": "content-loading-symbolic",
            "stopped": "media-playback-stop-symbolic", "next": "media-skip-forward-symbolic"}.get(state)


def by_stage(projects: list) -> dict:
    """The projects per stage, in board order; an unknown stage counts as Goal (never lost)."""
    known = {code for code, _label in STAGES}
    groups = {code: [] for code, _label in STAGES}
    for project in projects:
        stage = project.get("stage")
        groups[stage if stage in known else "goal"].append(project)
    return groups


def messages_waiting(count: int) -> str:
    return _("1 message waiting") if count == 1 else _("{0} messages waiting").format(count)


def can_message(project) -> bool:
    """The message box is offered: the project's run is active (and not its team setup)."""
    return (isinstance(project, dict) and project.get("status") in MESSAGE_STATUSES
            and isinstance(project.get("run_id"), str) and project.get("phase") != "setup")


def message_state(message: dict, agent_name=None) -> str:
    """A message's line under its text: waiting with its time, or delivered with the agent, role and
    phase it went to."""
    if message.get("state") == "delivered":
        to = message.get("delivered_to")
        at = when(message.get("delivered_at") or message.get("at"))
        if not isinstance(to, dict):
            return " · ".join(p for p in (_("Delivered"), at) if p)
        agent = str(to.get("agent") or "")
        who = " · ".join(p for p in ((agent_name(agent) if agent_name and agent else agent),
                                     role(to.get("role"), planning=to.get("phase") == "planning")
                                     if to.get("role") is not None else "") if p)
        phase = _("Planning") if to.get("phase") == "planning" else _("Execution")
        return " · ".join(p for p in (_("Delivered to {0} ({1})").format(who, phase), at) if p)
    return " · ".join(p for p in (_("Waiting for the next assignment"), when(message.get("at"))) if p)


def footer_actions(project, plan_text: str, dirty: bool, running: bool, approved: bool, has_team: bool,
                   has_run_team: bool | None = None) -> list:
    """The project page's footer: [(label, operation, enabled)] in Maprisma's order. Skip planning only
    with an execution team and an empty plan, not while old agents still stop or existing changes need
    a review first (Run asks for that), nor for a stopped run."""
    status_ = project.get("status") if isinstance(project, dict) else None
    view = project if isinstance(project, dict) else {}
    skip = (not running and (has_team if has_run_team is None else has_run_team) and not plan_text.strip()
            and view.get("processes_stopping") is not True and view.get("needs_reconciliation") is not True
            and status_ not in ("paused", "interrupted", "failed"))
    actions = [
        (_("Save project"), "save", not running and (dirty or project is None)),
        (_("Draft plan with AI"), "plan", not running and has_team),
        (_("Skip planning"), "skip_plan", skip),
        (_("Approve plan"), "review", not running and bool(plan_text.strip()) and (not approved or status_ == "completed")),
        (_("Run project"), "run", not running and approved and status_ == "ready"),
    ]
    if running:
        actions.append((_("Retry pause") if status_ == "pausing" else _("Pause project"), "pause", True))
    if status_ in ("paused", "interrupted", "failed"):
        actions.append((_("Continue project"), "continue", not dirty))
    if status_ == "awaiting_acceptance":
        actions.append((_("Accept result"), "accept", not running and not dirty))
        actions.append((_("Request rework"), "rework", not running and not dirty))
    if project is not None:
        actions.append((_("Delete project"), "delete", not running))
    return actions


def primary_action(actions: list, dirty: bool):
    """The one action a narrow footer keeps (the others go under More): an edit saves first."""
    preferred = (["save"] if dirty else []) + ["pause", "accept", "continue", "run", "review", "save", "plan"]
    for operation in preferred:
        for action in actions:
            if action[1] == operation and action[2]:
                return action
    return None


# --- what a chosen agent can and cannot do (the team member's shield symbol) ---------------------

ABILITIES_NAME = "What this agent can and cannot do"
ABILITIES_NONE = "Choose an agent to see what it can do."


# --- access levels, plan needs and steps left to the user (Maprisma task 104, project_access.dart) ----

_ACCESS_LABELS = {"read-only": "Read-only", "project-edit": "Edit project files",
                  "project-commands": "Edit + commands",
                  "project-autonomous": "Work independently in project"}
# The capability facts in display order with their labels.
CAPABILITY_LABELS = (("shell", "Run commands"), ("outside_project", "Install outside the project"),
                     ("git_commit", "Commit with git"), ("git_push", "Push with git"),
                     ("network", "Use the network"))
_NEED_LABELS = {"edit": "Edit files", "build": "Build the project", "test": "Run tests", "install": "Install",
                "commit": "Commit", "push": "Push", "network": "Network access"}
_RANK = {"read-only": 0, "project-edit": 1, "project-commands": 2, "project-autonomous": 3}
# The Edit + commands risk note under the access choice: agent-neutral, each agent's own limits are in
# its shield (review round 2).
COMMANDS_RISK = ("Higher risk: runs commands on this PC, and builds and tests run the project's own code. "
                 "The shield shows this agent's limits.")
ALLOW_PUSH = ("Allow push", "Members with Edit + commands may push to the project's git remote.")
GAPS_PROMPT = "Approve anyway and these steps are left to you, or change the team's access first."
GUESSED_NEEDS = "Guessed from the words of the goal and plan."
LEAVE_TO_ME = "Leave these to me"
PARTIAL = "Done, steps left to you"


def access_label(mode) -> str:
    """The label of an access level."""
    return _(_ACCESS_LABELS.get(mode, "Edit project files"))


def default_access(modes) -> str:
    """The level a new member gets: Edit files where the profile has it, never the higher-risk
    Edit + commands on its own."""
    found = [str(mode) for mode in modes] if isinstance(modes, (list, tuple)) else []
    if not found or "project-edit" in found:
        return "project-edit"
    if "read-only" in found:
        return "read-only"
    return found[0]


def capabilities_at(profile, access: str, allow_push: bool = False):
    """The capability facts of `profile` at `access` (the push variant with Allow push when the
    profile has one), or None when it declares none."""
    found = profile.get("capabilities") if isinstance(profile, dict) else None
    if not isinstance(found, dict):
        return None
    level = "project-commands-push" if access in ("project-commands", "project-autonomous") and allow_push \
        and isinstance(found.get("project-commands-push"), dict) else access
    facts = found.get(level)
    if not isinstance(facts, dict):
        return None
    return {str(key): value is True for key, value in facts.items()}


def need_label(need) -> str:
    """A plan's need as the user reads it."""
    return _(_NEED_LABELS[need]) if need in _NEED_LABELS else str(need)


def capability_line(facts: dict) -> str:
    """One line for a level: what the agent can do and can't do there."""
    can = ([_("Edit files")] if facts.get("edit") is True else []) \
        + [_(label) for fact, label in CAPABILITY_LABELS if facts.get(fact) is True]
    cannot = [_(label) for fact, label in CAPABILITY_LABELS if facts.get(fact) is not True]
    parts = []
    if can:
        parts.append(_("Can") + ": " + ", ".join(can))
    if cannot:
        parts.append(_("Can't") + ": " + ", ".join(cannot))
    return " · ".join(parts)


def _raises(gap: dict, team) -> tuple:
    """(level, the executing members of `team` that this gap's suggestion would raise)."""
    level = gap.get("suggest_access")
    if not isinstance(level, str) or level not in _RANK:
        return None, []
    able = {str(agent) for agent in gap.get("members") or []}
    return level, [m for m in team or [] if isinstance(m, dict) and m.get("role") != "reviewer"
                   and m.get("agent") in able and _RANK.get(m.get("access"), 1) < _RANK[level]]


def suggest_label(gaps, team):
    """The label of the button that changes the team as the gaps suggest, from what it would really
    change (review round 1); None when it would change nothing."""
    edit = commands = push = False
    for gap in gaps or []:
        if not isinstance(gap, dict):
            continue
        level, raised = _raises(gap, team)
        if raised:
            if level == "project-commands":
                commands = True
            else:
                edit = True
        if gap.get("needs_allow_push") is True:
            push = True
    if commands and push:
        return _("Use Edit + commands and Allow push")
    if commands:
        return _("Use Edit + commands")
    if push:
        return _("Turn on Allow push")
    if edit:
        return _("Use Edit project files")
    return None


def use_suggested(gaps, team) -> bool:
    """Gives the members of `team` (changed in place) the access the gaps suggest, never lowering
    one; True when Allow push is needed too."""
    push = False
    for gap in gaps or []:
        if not isinstance(gap, dict):
            continue
        level, raised = _raises(gap, team)
        for member in raised:
            member["access"] = level
        if gap.get("needs_allow_push") is True:
            push = True
    return push


def gap_hint(gap: dict) -> str:
    """What a gap's suggestion says."""
    if gap.get("suggest_access") is None:
        return _("No agent of this team can do this.")
    if gap.get("needs_allow_push") is True:
        return _("Possible with Edit + commands and Allow push.")
    if gap.get("suggest_access") == "project-commands":
        return _("Possible with Edit + commands.")
    return _("Possible with Edit project files.")


def gaps_of(project) -> list:
    """A project's access gaps (task 104), each a dict."""
    if not isinstance(project, dict):
        return []
    return [gap for gap in project.get("access_gaps") or [] if isinstance(gap, dict)]


def gaps_title(gaps) -> str:
    return _("This team can't: {0}").format(", ".join(need_label(gap.get("need")) for gap in gaps))


def gap_lines(gaps) -> list:
    return [f"• {need_label(gap.get('need'))}: {gap_hint(gap)}" for gap in gaps]


def card_access_line(project) -> str | None:
    """A card's amber line: a run that left steps to the user, or the steps this team can't do (before
    approval); None without either."""
    if not isinstance(project, dict):
        return None
    if project.get("partial") is True:
        return _(PARTIAL)
    gaps = gaps_of(project)
    if project.get("approval_valid") is not True and gaps:
        return gaps_title(gaps)
    return None


def is_partial(project) -> bool:
    """A completed run with steps left to the user (its status stays completed)."""
    return isinstance(project, dict) and project.get("partial") is True


def status_line(project) -> str:
    """The project page's status: Done, steps left to you for a partial run (its status stays
    completed), else the status (review round 1: also on the board's project page)."""
    if isinstance(project, dict) and project.get("partial") is True:
        return _(PARTIAL)
    return status(project.get("status") if isinstance(project, dict) else None)


def steps_left_entry(entry: dict, agent_name=None) -> str:
    """One step left to the user: an accepted gap, an agent stopped at a denied command, or a step an
    agent says it left undone."""
    agent = str(entry.get("agent") or "")
    name = (agent_name(agent) if agent_name and agent else None) or agent
    kind = entry.get("kind")
    if kind == "gap":
        return _("{0} (the team's access doesn't allow it)").format(need_label(entry.get("need")))
    if kind == "denied":
        return _("{0} stopped at a command it may not run; the rest of its work was not done.").format(name)
    text = str(entry.get("text") or "")
    return f"{name}: {text}" if name else text


def steps_left(project, agent_name=None) -> list:
    """The bullet lines of a partial project's steps left to the user (none unless partial)."""
    if not isinstance(project, dict) or project.get("partial") is not True:
        return []
    return [f"• {steps_left_entry(entry, agent_name)}" for entry in project.get("not_done") or []
            if isinstance(entry, dict)]


def execution_argv(profile: dict, member: dict, planning: bool, allow_push: bool) -> list:
    """The argv this member launches with in execution (review round 1: the core's choice per access
    level and Allow push), for the Team tab's Execution command."""
    if planning or member.get("role") == "reviewer" or member.get("access") == "read-only":
        argv = profile.get("plan_argv")
    elif member.get("access") in ("project-commands", "project-autonomous"):
        argv = profile.get("run_commands_push_argv") if allow_push \
            and isinstance(profile.get("run_commands_push_argv"), list) else profile.get("run_commands_argv")
    else:
        argv = profile.get("run_argv")
    return list(argv) if isinstance(argv, list) else []


def agent_abilities(profile: dict, access: str, allow_push: bool = False) -> dict:
    """Maprisma's AgentAbilities.of (project_agent_hint.dart): from the facts of the agent's managed
    profile (adapters' [project]) what it can and cannot do in a project. can/cannot: translated
    lines; here: what this member does in this team; details: the profile's permissions sentence.
    How it reads (all files, or only code structure like goose) is in that sentence; the lists only
    name what differs by profile."""
    can, cannot = [], []

    def add(yes: bool, text: str):
        (can if yes else cannot).append(_(text))

    def option(value) -> bool:
        return isinstance(value, str) and value.startswith("--")
    modes = profile.get("access_modes")
    modes = list(modes) if isinstance(modes, list) else ["read-only", "project-edit"]
    # Only a member whose access the profile offers edits (a stale or unknown value is refused by the
    # core, so it is not editing either).
    editing = access in modes and access in ("project-edit", "project-commands", "project-autonomous")
    if "project-edit" not in modes:
        cannot.append(_("Edit project files"))
    elif not editing:
        cannot.append(_("Edit project files (read-only in this team)"))   # the profile could, this member does not
    else:
        can.append(_("Edit project files"))
    # What its level allows (task 104), as the adapter declares it.
    facts = capabilities_at(profile, access, allow_push) if editing else None
    if facts is not None:
        for fact, label in CAPABILITY_LABELS:
            add(facts.get(fact) is True, label)
    # The same conditions the core checks before it starts the agent.
    model = option(profile.get("model_option"))
    add(model, "Choose a model")
    add(model and option(profile.get("provider_option")), "Use a local LLM from the map")
    definitions = profile.get("subagent_definitions")
    add(profile.get("native_subagents") is True and option(profile.get("subagent_option"))
        and isinstance(definitions, dict) and bool(definitions), "Use native subagents")
    setup = profile.get("setup_argv")
    add(isinstance(setup, list) and bool(setup), "Propose a team")
    details = str(profile.get("permissions") or "").strip()
    return {"can": can, "cannot": cannot,
            "here": _("In this team: read-only") if not editing
            else _("In this team: works independently in project") if access == "project-autonomous"
            else _("In this team: edits files and runs commands") if access == "project-commands"
            else _("In this team: edits project files"),
            "details": _(details) if details else ""}


def abilities_text(profile: dict | None, access: str, allow_push: bool = False) -> str:
    """The hint's whole text: the member's part in the team, ✓ and ✗ lines, the profile's sentence."""
    if profile is None:
        return _(ABILITIES_NONE)
    found = agent_abilities(profile, access, allow_push)
    lines = [found["here"], "", *(f"✓ {c}" for c in found["can"]), *(f"✗ {c}" for c in found["cannot"])]
    if found["details"]:
        lines += ["", found["details"]]
    return "\n".join(lines)
