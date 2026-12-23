"""Agent adapters as data (docs/adapter-format.md): adapters/<command>.toml read, checked and turned
into the same harnesses.Harness a harness_<command>.py module builds. Texts are English; they are
translated where they are shown (i18n), like the app's own.

Nothing in a TOML file runs: what an adapter cannot say as a fact (a session store of its own, edits
of an agent's config text) comes from readers the app has (READERS, USAGE, …) or from its hooks:
adapters/<command>.py beside the TOML (in an add-on: hooks.py), functions with fixed names (HOOKS) at
the places the TOML marks "hook".
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import tomllib
import types
from pathlib import Path
from typing import Callable

import harnesses
from harnesses import Harness, LocalLlm, Mcp, Sessions, Skills, Way, ref
from i18n import _

ADAPTERS = Path(__file__).resolve().parent / "adapters"
MAX_BYTES = 256 * 1024


class AdapterError(ValueError):
    """An adapter file that cannot be used: the message names the file and the key."""


# --- what a file may hold ------------------------------------------------------------------------

STR, BOOL, INT, STRS, TABLE, TABLES = "text", "true/false", "a number", "a list of texts", "a table", "tables"
TABLE_OR_HOOK, HOOK = "a table or \"hook\"", "\"hook\""
# The hooks' fixed names: the functions a hook file may give, each used where the TOML says "hook".
HOOKS = ("sessions", "security", "local_llm_connected", "local_llm_active", "local_llm_transform",
         "skills_listed", "skills_write", "mcp_read", "mcp_write", "mcp_native", "details",
         "models_choices", "models_plan")

TOP = {"command": STR, "name": STR, "label": STR, "full_name": STR, "icon": STR, "icon_font": STR,
       "spec": STR, "package": STR, "package_only": BOOL, "own_install_counts": BOOL, "install_marks": STRS,
       "short_version": BOOL,
       "offered": BOOL, "short_model_flag": BOOL, "fixed_provider": STR, "self_served": BOOL, "homepage": STR,
       "data": STRS, "install": TABLES, "update": TABLE, "sessions": TABLE, "skills": TABLE, "mcp": TABLE,
       "access": TABLE, "security": TABLE, "login_status": TABLE, "installer": STR, "usage": STR,
       "local_llm": TABLE, "ask": TABLE, "configure": TABLES, "home": STR, "activity": STRS, "details": TABLE,
       "program_dir": STR, "start": STRS, "web_search": BOOL, "chat_app": BOOL, "herdr": STR, "research": TABLE, "rewrite": TABLE, "task": TABLE, "closed": TABLE, "advise": TABLE,
       "models": TABLE, "tools": TABLE, "replies": TABLE, "subagents": TABLE, "plan_limits": TABLE,
       "project": TABLE, "acp": TABLE}
WAY = {"kind": STR, "spec": STR, "tool": STR, "argv": STRS, "sudo": BOOL, "url": STR, "note": STR,
       "update": STRS, "packages": "a list of [manager, name]"}
UPDATE = {"self": STRS, "latest": STR}
# One prompt, one answer, without tools, and the games the app may play with it (AI Playground's chess
# tab). Since 2.3.5 (Maprisma 2.2.4) no prompt is ever in argv (other local accounts read
# /proc/<pid>/cmdline): stdin = true (the text on stdin) or "agy-stream-json" (one stream-json user
# event on stdin, the answer as stream-json events), or, for an agent that cannot read stdin,
# "{prompt_file}" (a private file's path) or "{prompt_file_instruction}" (a fixed sentence naming that
# file) as an argument of its own.
ASK = {"argv": STRS, "note": STR, "games": STRS, "effort": TABLE, "stdin": "a value"}
GAMES = ("chess",)
# How long the agent may think (AI Playground's Thinking time): per level, its own options for how
# hard the model thinks (ask.effort), put in before the prompt.
THINKING = ("quick", "normal", "deep", "max")
ACTIVITY_FORMS = ("claude-files", "codex-jsonl", "pi-files", "trajectory-sqlite")   # agent_activity_report.FORMS
SESSIONS = {"reader": STR, "hook": BOOL, "note": STR, "note_args": STRS,
            "activity_reader": STR, "activity_dir": STR, "extra_dir_option": STR}
DETAILS = {"reader": STR, "dir": STR, "hook": BOOL}     # its model and providers, read from its settings
MODELS = {"reader": STR, "hook": BOOL}                  # the online models it can be switched to
TOOLS = {"file": STR, "key": STR}                       # the tools it is given (a JSON list)
# One prompt with no tools but the web (research: Add skills and MCP look-ups, the daily AI checks;
# output: how its answer and token use come back, ai_helper.OUTPUTS), or none at all (rewrite: a
# skill rewritten for an MCP server's new tools); the agent itself, never a shell. task: the agent
# started in a terminal tab with a first prompt ("Do it with …"), asking before each step itself: its
# stdin is the terminal, so the prompt waits in a private file ("{prompt_file}" or
# "{prompt_file_instruction}"; "{prompt}", in add-ons signed before, means the instruction too).
# research: the prompt on stdin (stdin = true; an add-on signed before this key whose argv holds no
# placeholder reads stdin as well), only "{schema}" in argv.
RESEARCH, REWRITE, TASK = {"argv": STRS, "output": STR, "stdin": BOOL}, {"argv": STRS}, {"argv": STRS}
# What closes it in when the map starts it (agent_guard): options right after the program for its
# look-ups and rewrites, for its task tabs, and per MCP server in its [mcp] file ("{name}").
CLOSED = {"background": STRS, "task": STRS, "mcp_off": STRS, "home_env": STR}
# [advise] (an agent as the local helper) is retired since 2.4.0: the local helper is a model server the
# app asks itself (local_helper). The table is still accepted in add-ons signed before, and never read.
OUTPUTS = ("text", "claude-json", "codex-jsonl")
# Its session files, for how fast its latest reply came (the map's "t/s"): the folder, how many
# folders deep the files are in it, and their format (one usage_box.FORMATS has).
REPLIES = {"folder": STR, "depth": INT, "format": STR, "contexts": TABLE}   # contexts: model name prefix -> tokens
REPLY_FORMATS = ("claude-jsonl", "codex-jsonl", "pi-jsonl")
SUBAGENTS = {"format": STR, "path": STR}
# Its managed AI Project Center commands (project_center.py, Maprisma task 082): planning/review (plan,
# read-only), execution (run), the team-setup helper (setup, no tools); the prompt on stdin (stdin = true
# or "agy-stream-json", for every phase) or in a private file ("{prompt_file}" /
# "{prompt_file_instruction}" once per argv as a word of its own), never "{prompt}" (2.3.5) and never
# "--" (options for model, provider and subagents follow the template), the access modes it
# really has, the options that pick a model / provider / native subagents, and those subagents.
# Edit + commands (Maprisma task 104): run_commands, and run_commands_push for a project with Allow push;
# what each access level can do (capabilities.<level>), and the line its output has when it stopped at a
# command it may not run (denied_marker).
ACP = {"argv": STRS, "companion": STR, "protocol_version": INT, "capabilities": TABLE, "project_enforced": BOOL}
ACP_CAPABILITIES = ("file_read", "file_write", "terminal", "mcp_pass_through")
PROJECT = {"setup": STRS, "plan": STRS, "run": STRS, "run_commands": STRS, "run_commands_push": STRS,
           "stdin": "a value", "capabilities": TABLE, "denied_marker": STR, "permissions": STR, "access_modes": STRS,
           "model_option": STR, "provider_option": STR, "budget_option": STR, "timeout_option": STR,
           "native_subagents": BOOL, "subagent_option": STR,
           "subagent_definitions": TABLE, "env": TABLE, "cli_sandbox_enforced": BOOL}
PROJECT_SUBAGENT = {"description": STR, "prompt": STR, "tools": STRS}
# The access levels a team member can have, and what an adapter declares it can do in each
# ([project.capabilities.<level>]; project-commands-push is project-commands with the project's Allow push).
PROJECT_PHASES = ("setup", "plan", "run", "run_commands", "run_commands_push")
PROJECT_ACCESS = ("read-only", "project-edit", "project-commands", "project-autonomous")
PROJECT_CAPABILITY_LEVELS = (*PROJECT_ACCESS, "project-commands-push")
PROJECT_CAPABILITIES = ("edit", "shell", "network", "outside_project", "git_commit", "git_push")
# Its plan's limits where no Omarchy collector is: asked of the agent's own program (argv: plain words,
# starting with its command) over a protocol the app speaks (LIMIT_RPCS); no prompt, no credential read.
# home_env: a variable that moves the agent's home, and its access files and store file with it (each
# by its name); store: a plain setting (file ~/…, format, dotted key) naming where its sign-in is kept,
# outside the access files (a keyring) for any value other than `files`: then only the program can tell.
PLAN_LIMITS = {"rpc": STR, "argv": STRS, "home_env": STR, "store": TABLE}
STORE = {"file": STR, "format": STR, "key": STR, "files": STR}
LIMIT_RPCS = ("codex-app-server",)
SUBAGENT_FORMATS = ("claude-projects", "opencode-db", "codex-rollouts", "copilot-events", "goose-db")
SKILLS = {"dirs": STRS, "own": STR, "listed": TABLE_OR_HOOK, "settings_list": BOOL, "settings_file": STR,
          "write": HOOK}
LISTED = {"file": STR, "format": STR, "key": STR}       # extra skill folders a settings file lists
MCP = {"path": STR, "format": STR, "key": STR, "shape": STR, "in_app": STR, "defaults": TABLE,
       "read": HOOK, "write": HOOK, "native": HOOK}
LOCAL_LLM = {"files": STRS, "hooks": BOOL}             # the files connect.plan edits, by the local_llm_* hooks
LOGIN_STATUS = {"argv": STRS, "no": STR, "yes": STR}     # a command whose output says signed in or not
ACCESS = {"how": STR, "login": STR, "files": STRS, "env": STRS, "local_ok": BOOL, "logins": TABLES, "key": TABLE,
          "logout": STRS, "per_token": BOOL,   # per_token: every sign-in is an API key (no plans with limits)
          "extra_file": STR, "extra_key": STR, "extra_url": STR}   # paid usage beyond the plan: where to read or check it
LOGIN = {"label": STR, "argv": STRS, "note": STR}
CONFIGURE = {"label": STR, "argv": STRS, "note": STR}    # its own setup command, in a terminal (Configure…)
KEY = {"var": STR, "url": STR, "stdin": STRS, "env_file": STR}
SECURITY = {"file": STR, "format": STR, "settings": TABLES, "rules": TABLES, "note": STR, "hook": BOOL,
            "sandbox": STR, "asks": STR}     # the settings that are its sandbox / when it asks first
SETTING = {"key": STR, "title": STR, "explain": STR, "default": "a value", "recommended": "a value",
           "terms": STRS, "editable": BOOL, "choices": TABLES, "current_if": STR, "warn": TABLE}
WARN = {"title": STR, "explain": STR, "fix": STR}         # a low risk shown while a risk-1 choice is set
CHOICE = {"value": "a value", "unset": BOOL, "label": STR, "explain": STR, "risk": INT}
RULE = {"key": STR, "title": STR, "also": STR, "keys_where": TABLE}   # also: a second file to fall back on;
                                                                        # keys_where: the table's keys whose
                                                                        # entry has these values
REQUIRED = {"top": ("command", "name"), "way": ("kind",), "login": ("label", "argv"), "configure": ("label", "argv"), "key": ("var",),
            "setting": ("key", "title", "explain", "choices"), "choice": ("label", "explain"),
            "rule": ("key", "title"), "security": ("file", "format"), "access": ("how",), "skills": ("dirs", "own"),
            "listed": ("file", "format", "key"), "login_status": ("argv", "no", "yes"), "ask": ("argv",)}

# Readers and version sources the app has; a file names them.
READERS = {"claude-files": ("claude_sessions", "collect_by_id"),
           "codex-files": ("agent_sessions", "codex_files"), "pi-files": ("agent_sessions", "pi_files"),
           "dsh-files": ("agent_sessions", "dsh_files"), "omp-db": ("agent_sessions", "omp_db"),
           "goose-db": ("agent_sessions", "goose_db"), "gemini-files": ("agent_sessions", "gemini_files"),
           "openclaw-db": ("agent_sessions", "openclaw_db"), "crush-db": ("agent_sessions", "crush_db")}
LATEST = {"claude-channel": ("agent_updates", "claude_channel_latest")}
INSTALLERS = {"agy": ("install_ctl", "Agy"), "dsh": ("install_ctl", "Dsh"),   # installers the app has
              "bionic": ("install_ctl", "Bionic")}
USAGE = {"pi": ("agent_status", "pi"), "hermes": ("agent_status", "hermes"),      # usage readers the app has
         "opencode": ("agent_status", "opencode")}
DETAIL_READERS = {name: ("agent_readers", function) for name, function in (     # model + providers readers
    ("claude", "claude"), ("codex", "codex"), ("copilot", "copilot"), ("cursor", "cursor"),
    ("opencode", "opencode"), ("pi", "pi_like"), ("hermes", "hermes"), ("dsh", "dsh"), ("openclaw", "openclaw"),
    ("goose", "goose"), ("agy", "agy"), ("gemini", "gemini"), ("grok", "grok"), ("crush", "crush"),
    ("lmstudio-app", "bionic"))}
MODEL_READERS = {"claude": ("online_models", "claude_choices", "claude_plan"),       # online model switchers
                 "codex": ("online_models", "codex_choices", "codex_plan")}
FORMATS = ("json", "toml", "yaml")


def _fits(value, kind: str) -> bool:
    if kind == STR:
        return isinstance(value, str)
    if kind == BOOL:
        return isinstance(value, bool)
    if kind == INT:
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == STRS:
        return isinstance(value, list) and all(isinstance(v, str) for v in value)
    if kind == TABLE:
        return isinstance(value, dict)
    if kind == TABLES:
        return isinstance(value, list) and all(isinstance(v, dict) for v in value)
    if kind == TABLE_OR_HOOK:
        return isinstance(value, dict) or value == "hook"
    if kind == HOOK:
        return value == "hook"
    if kind == "a list of [manager, name]":
        return isinstance(value, list) and all(isinstance(v, list) and len(v) == 2 and
                                               all(isinstance(x, str) for x in v) for v in value)
    return True                                                       # "a value": any TOML value


def _check(table: dict, allowed: dict, where: str, required: tuple = ()) -> None:
    for key, value in table.items():
        if key not in allowed:
            raise AdapterError(f"{where}: unknown key “{key}”")
        if not _fits(value, allowed[key]):
            raise AdapterError(f"{where}.{key}: must be {allowed[key]}")
    for key in required:
        if key not in table:
            raise AdapterError(f"{where}: “{key}” is missing")


# [project.env.<plan|run|setup|run_commands|run_commands_push>]: fixed variables for that phase's process only. Only audited names
# (project_center._valid_env checks the same list at every dispatch, with the values each may take): a
# variable such as NODE_OPTIONS or PYTHONPATH would load code into the agent. GOOSE_MODE: goose's approval
# mode, which has no flag (goose.toml).
PROJECT_ENV_NAMES = {
    "GOOSE_MODE": ("auto", "approve", "smart_approve", "chat"),
    # Copilot: turn off what the user's own environment could switch on (only "false" is accepted).
    "COPILOT_ALLOW_ALL": ("false",),
    "COPILOT_ASSISTED_APPROVAL": ("false",),
    "GITHUB_COPILOT_PROMPT_MODE_EXTENSIONS": ("false",),
    "GITHUB_COPILOT_PROMPT_MODE_REPO_HOOKS": ("false",),
    "GITHUB_COPILOT_PROMPT_MODE_WORKSPACE_MCP": ("false",),
    "COPILOT_AUTO_UPDATE": ("false",),
}


def check_project_env(env, name: str) -> None:
    if not isinstance(env, dict):
        raise AdapterError(f"{name}: project.env must be a table")
    for phase, values in env.items():
        if phase not in PROJECT_PHASES or not isinstance(values, dict):
            raise AdapterError(f"{name}: project.env.{phase} must be a table "
                               "(plan, run, setup, run_commands or run_commands_push)")
        for key, value in values.items():
            if value not in PROJECT_ENV_NAMES.get(key, ()):
                raise AdapterError(f"{name}: invalid project.env.{phase} variable “{key}”")


PROMPT, PROMPT_FILE, PROMPT_FILE_INSTRUCTION = "{prompt}", "{prompt_file}", "{prompt_file_instruction}"
PROMPT_FILES = (PROMPT_FILE, PROMPT_FILE_INSTRUCTION)
AGY_STREAM_JSON = "agy-stream-json"
STDIN_MODES = (True, AGY_STREAM_JSON)
PROMPT_TABLES = ("ask", "research", "project")


def _strs(value) -> list:
    return value if isinstance(value, list) and all(isinstance(v, str) for v in value) else []


def _file_ok(argv: list) -> bool:
    """One "{prompt_file}" or "{prompt_file_instruction}", as an argument of its own, and no "{prompt}"."""
    return sum(a in PROMPT_FILES for a in argv) == 1 and not any(
        (PROMPT in a) or (any(f in a for f in PROMPT_FILES) and a not in PROMPT_FILES) for a in argv)


def stdin_mode(table: dict):
    """A table's stdin value when it says how the prompt goes on stdin (True, "agy-stream-json"), else None."""
    value = table.get("stdin")
    return value if value is True or value == AGY_STREAM_JSON else None


def _stdin_ok(table: dict, argv_lists: list) -> bool:
    """The prompt on stdin (table["stdin"] true or "agy-stream-json"), or a private file for every argv;
    never "{prompt}" (Maprisma 2.2.4 adapter_data._stdin_ok)."""
    if any(any(PROMPT in a for a in argv) for argv in argv_lists):
        return False
    if stdin_mode(table) is not None:
        return not any(any(f in a for f in PROMPT_FILES) for argv in argv_lists for a in argv)
    return "stdin" not in table and all(_file_ok(argv) for argv in argv_lists)


def _research_ok(research: dict) -> bool:
    """A look-up's prompt goes on stdin: no prompt placeholder in its argv, and stdin true when given.
    An add-on signed before the stdin key (Maprisma 0.14.3, bundled here) whose argv holds none read
    stdin already (agent_profiles.research_input), so it is kept; Maprisma 2.2.4 needs stdin = true."""
    argv = _strs(research.get("argv"))
    return not any(PROMPT in a or any(f in a for f in PROMPT_FILES) for a in argv) \
        and ("stdin" not in research or research["stdin"] is True)


def argv_prompt_tables(data: dict) -> list:
    """The tables of runs without a terminal (ask, research, project) that would put the prompt into
    argv, which other local accounts can read in /proc: an add-on signed before 2.3.5 (Maprisma
    2.2.4). The app leaves them out (the add-on's other facts still work), never fills them in from
    its own adapter (fail closed), and the Add-ons page says why (addons.PROMPT_ARGV_REASON)."""
    refused = []
    ask = data.get("ask")
    if isinstance(ask, dict) and not _stdin_ok(ask, [_strs(ask.get("argv"))]):
        refused.append("ask")
    research = data.get("research")
    if isinstance(research, dict) and not _research_ok(research):
        refused.append("research")
    project = data.get("project")
    if isinstance(project, dict) and not _stdin_ok(project, [_strs(project[op]) for op in PROJECT_PHASES
                                                             if op in project]):
        refused.append("project")
    return refused


def without_argv_prompts(data: dict) -> dict:
    """`data` without the tables argv_prompt_tables() refuses."""
    refused = argv_prompt_tables(data)
    return {key: value for key, value in data.items() if key not in refused}


def _check_project(project: dict, command: str, name: str) -> None:
    _check(project, PROJECT, f"{name}: project")
    for key in PROJECT_PHASES:
        argv = project.get(key)
        if argv is None:
            continue
        if not argv or argv[0] != command or "--" in argv \
                or any("{" in a and a not in PROMPT_FILES and not a.startswith("{\"") for a in argv) \
                or not _stdin_ok(project, [argv]):
            raise AdapterError(f"{name}: project.{key} must start with “{command}”, without “--”; the prompt goes "
                               "on stdin (stdin = true or \"agy-stream-json\") or into “{prompt_file}” / "
                               "“{prompt_file_instruction}” once as an argument of its own, never into argv")
    for key in ("model_option", "provider_option", "subagent_option", "budget_option", "timeout_option"):
        if key in project:
            opt = project[key]
            if not opt or not opt.startswith("--") or "\x00" in opt or any(c.isspace() for c in opt):
                raise AdapterError(f"{name}: project.{key} must be an option starting with “--”")
    if "run_commands_push" in project and "run_commands" not in project:
        raise AdapterError(f"{name}: project.run_commands_push needs project.run_commands")
    modes = project.get("access_modes", [])
    if any(mode not in PROJECT_ACCESS for mode in modes):
        raise AdapterError(f"{name}: project.access_modes may only hold {', '.join(PROJECT_ACCESS)}")
    if "project-commands" in modes and "run_commands" not in project:
        raise AdapterError(f"{name}: project.access_modes project-commands needs project.run_commands")
    if project.get("cli_sandbox_enforced") is True:
        if "run_commands" not in project:
            raise AdapterError(f"{name}: project.cli_sandbox_enforced needs project.run_commands")
        if project.get("capabilities", {}).get("project-commands", {}).get("outside_project") is True:
            raise AdapterError(f"{name}: project.cli_sandbox_enforced cannot combine with outside_project = true")
        if project.get("capabilities", {}).get("project-commands-push", {}).get("outside_project") is True:
            raise AdapterError(f"{name}: project.cli_sandbox_enforced cannot combine with push outside_project = true")
    if "project-autonomous" in modes and project.get("cli_sandbox_enforced") is not True:
        raise AdapterError(f"{name}: project.access_modes project-autonomous needs project.cli_sandbox_enforced = true")
    for level, facts in project.get("capabilities", {}).items():
        if level not in PROJECT_CAPABILITY_LEVELS or not isinstance(facts, dict):
            raise AdapterError(f"{name}: invalid project.capabilities.{level}")
        for key, value in facts.items():
            if key not in PROJECT_CAPABILITIES or not isinstance(value, bool):
                raise AdapterError(f"{name}: invalid project.capabilities.{level}.{key}")
    if "denied_marker" in project and not project["denied_marker"].strip():
        raise AdapterError(f"{name}: empty project.denied_marker")
    for sub, definition in project.get("subagent_definitions", {}).items():
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", sub) or not isinstance(definition, dict):
            raise AdapterError(f"{name}: project.subagent_definitions.{sub} must be a table with a plain name")
        _check(definition, PROJECT_SUBAGENT, f"{name}: project.subagent_definitions.{sub}",
               ("description", "prompt"))
    if project.get("subagent_definitions") and not (project.get("native_subagents") and project.get("subagent_option")):
        raise AdapterError(f"{name}: project.subagent_definitions need native_subagents and subagent_option")
    check_project_env(project.get("env", {}), name)


def check(data: dict, name: str) -> None:
    """Refuse a file with an unknown key, a value of the wrong type or a missing one."""
    _check(data, TOP, name, REQUIRED["top"])
    for i, way in enumerate(data.get("install", [])):
        _check(way, WAY, f"{name}: install[{i}]", REQUIRED["way"])
    _check(data.get("update", {}), UPDATE, f"{name}: update")
    if "ask" in data:
        _check(data["ask"], ASK, f"{name}: ask", REQUIRED["ask"])
        argv = data["ask"]["argv"]
        # The agent itself, never a shell or another program; the prompt on stdin (or in a private
        # file), never in argv (2.3.5).
        if not argv or argv[0] != data["command"] or not _stdin_ok(data["ask"], [argv]) \
                or argv.count("{effort}") > 1 or any("{effort}" in a and a != "{effort}" for a in argv):
            raise AdapterError(f"{name}: ask.argv must start with “{data['command']}”, its prompt on stdin "
                               "(stdin = true or \"agy-stream-json\") or in “{prompt_file}” / "
                               "“{prompt_file_instruction}”, never “{prompt}” (and “{effort}” at most once)")
        for level, args in data["ask"].get("effort", {}).items():
            if level not in THINKING:
                raise AdapterError(f"{name}: ask.effort “{level}” is not one the app has ({', '.join(THINKING)})")
            if not _fits(args, STRS) or not args or not args[0].startswith("-") \
                    or any("{prompt" in a or "{effort}" in a for a in args):
                raise AdapterError(f"{name}: ask.effort.{level} must be options (starting with “-”), "
                                   "without “{prompt}”")
        for game in data["ask"].get("games", []):
            if game not in GAMES:
                raise AdapterError(f"{name}: ask.games “{game}” is not one the app has ({', '.join(GAMES)})")
    for table, placeholders in (("research", ("{schema}",)), ("rewrite", ("{answer}",)),
                                ("task", (PROMPT, *PROMPT_FILES))):
        if table not in data:
            continue
        _check(data[table], {"research": RESEARCH, "rewrite": REWRITE, "task": TASK}[table], f"{name}: {table}",
               ("argv",))
        if data[table].get("output", "text") not in OUTPUTS:
            raise AdapterError(f"{name}: {table}.output “{data[table]['output']}” is not one the app has "
                               f"({', '.join(OUTPUTS)})")
        argv = data[table]["argv"]
        # research: the prompt on stdin; task: its one prompt placeholder ("{prompt}", from add-ons
        # signed before 2.3.5, means "{prompt_file_instruction}": the text never goes into argv).
        if not argv or argv[0] != data["command"] or any(
                "{" in a and a not in placeholders for a in argv) or any(argv.count(p) > 1 for p in placeholders) \
                or (table == "task" and sum(a in placeholders for a in argv) != 1) \
                or (table == "research" and not _research_ok(data[table])):
            raise AdapterError(f"{name}: {table}.argv must start with “{data['command']}”; "
                               f"{', '.join(placeholders)} each once at most, as an argument of its own")
    if "closed" in data:
        _check(data["closed"], CLOSED, f"{name}: closed")
        for key in ("background", "task", "mcp_off"):
            options = data["closed"].get(key, [])
            # Placeholders ("{prompt}", …) have no place here; JSON values ("{\"a\": 1}") do.
            if (options and not options[0].startswith("-")) or any(
                    re.search(r"\{[a-z]+\}", a.replace("{name}", "" if key == "mcp_off" else "{name}"))
                    for a in options):
                raise AdapterError(f"{name}: closed.{key} must be options (starting with “-”); only "
                                   "mcp_off may hold “{name}”, once in an argument")
        if not re.fullmatch(r"([A-Z_][A-Z0-9_]{0,63})?", data["closed"].get("home_env", "")):
            raise AdapterError(f"{name}: closed.home_env must be the name of an environment variable")
        off = data["closed"].get("mcp_off", [])
        if off and sum(a.count("{name}") for a in off) != 1:
            raise AdapterError(f"{name}: closed.mcp_off must hold “{{name}}” once")
    if "project" in data:
        _check_project(data["project"], data["command"], name)
    if "acp" in data:
        acp = data["acp"]
        _check(acp, ACP, f"{name}: acp", ("argv",))
        companion = acp.get("companion", "")
        if "companion" in acp and not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", companion):
            raise AdapterError(f"{name}: invalid acp.companion")
        allowed_bins = (data["command"], companion) if companion else (data["command"],)
        argv = acp["argv"]
        if not harnesses.configure_ok(argv, allowed_bins) or any(
                ph in a for a in argv for ph in (PROMPT, *PROMPT_FILES)):
            raise AdapterError(f"{name}: invalid acp.argv (must start with command or companion, no prompt placeholders)")
        if acp.get("protocol_version", 1) < 1:
            raise AdapterError(f"{name}: acp.protocol_version must be >= 1")
        for cap_key, cap_val in acp.get("capabilities", {}).items():
            if cap_key not in ACP_CAPABILITIES or not isinstance(cap_val, bool):
                raise AdapterError(f"{name}: invalid acp.capabilities “{cap_key}”")
    if "details" in data:
        _check(data["details"], DETAILS, f"{name}: details")
        if data["details"].get("reader", "") not in ("", *DETAIL_READERS):
            raise AdapterError(f"{name}: details.reader “{data['details']['reader']}” is not one the app has "
                               f"({', '.join(DETAIL_READERS)})")
    if "models" in data:
        _check(data["models"], MODELS, f"{name}: models")
        if data["models"].get("reader", "") not in ("", *MODEL_READERS):
            raise AdapterError(f"{name}: models.reader “{data['models']['reader']}” is not one the app has")
    if "tools" in data:
        _check(data["tools"], TOOLS, f"{name}: tools", ("file", "key"))
    if "replies" in data:
        _check(data["replies"], REPLIES, f"{name}: replies", ("folder", "format"))
        if data["replies"]["format"] not in REPLY_FORMATS:
            raise AdapterError(f"{name}: replies.format “{data['replies']['format']}” is not one the app has "
                               f"({', '.join(REPLY_FORMATS)})")
        if not data["replies"]["folder"].startswith("~/") or not 0 <= data["replies"].get("depth", 1) <= 4:
            raise AdapterError(f"{name}: replies.folder must start with “~/”, replies.depth be 0 to 4")
        if not all(isinstance(k, str) and len(k) <= 100 and _fits(v, INT) and 0 < v < 10 ** 9
                   for k, v in data["replies"].get("contexts", {}).items()):
            raise AdapterError(f"{name}: replies.contexts must map model name beginnings to token counts")
    if "subagents" in data:
        _check(data["subagents"], SUBAGENTS, f"{name}: subagents", ("format", "path"))
        if data["subagents"]["format"] not in SUBAGENT_FORMATS:
            raise AdapterError(f"{name}: subagents.format “{data['subagents']['format']}” is not one the app has "
                               f"({', '.join(SUBAGENT_FORMATS)})")
        if not data["subagents"]["path"].startswith("~/"):
            raise AdapterError(f"{name}: subagents.path must start with “~/”")
    for i, entry in enumerate(data.get("configure", [])):
        _check(entry, CONFIGURE, f"{name}: configure[{i}]", REQUIRED["configure"])
        # The agent itself and plain words: never a shell, never another program.
        if not harnesses.configure_ok(entry["argv"], (data["command"],)):
            raise AdapterError(f"{name}: configure[{i}].argv must start with “{data['command']}”, plain words")
    # Arguments for the agent itself: plain words, never a shell or another program.
    if data.get("start") and not harnesses.configure_ok([data["command"], *data["start"]], (data["command"],)):
        raise AdapterError(f"{name}: start must be plain words")
    if "plan_limits" in data:
        _check(data["plan_limits"], PLAN_LIMITS, f"{name}: plan_limits", ("rpc", "argv"))
        if data["plan_limits"]["rpc"] not in LIMIT_RPCS:
            raise AdapterError(f"{name}: plan_limits.rpc “{data['plan_limits']['rpc']}” is not one the app has "
                               f"({', '.join(LIMIT_RPCS)})")
        if not harnesses.configure_ok(data["plan_limits"]["argv"], (data["command"],)):
            raise AdapterError(f"{name}: plan_limits.argv must start with “{data['command']}”, plain words")
        if not re.fullmatch(r"([A-Z_][A-Z0-9_]{0,63})?", data["plan_limits"].get("home_env", "")):
            raise AdapterError(f"{name}: plan_limits.home_env must be the name of an environment variable")
        if "store" in data["plan_limits"]:
            store = data["plan_limits"]["store"]
            _check(store, STORE, f"{name}: plan_limits.store", ("file", "format", "key"))
            if store["format"] not in ("json", "toml") or not store["file"].startswith("~/"):
                raise AdapterError(f"{name}: plan_limits.store must be a json or toml file in ~/")
    sessions = data.get("sessions", {})
    _check(sessions, SESSIONS, f"{name}: sessions")
    if sessions.get("activity_reader", "claude-files") not in ACTIVITY_FORMS:
        raise AdapterError(f"{name}: sessions.activity_reader must be one of {', '.join(ACTIVITY_FORMS)}")
    if "activity_dir" in sessions and (not sessions["activity_dir"].startswith("~/")
                                       or ".." in Path(sessions["activity_dir"]).parts):
        raise AdapterError(f"{name}: sessions.activity_dir must be a folder in ~/")
    if "extra_dir_option" in sessions and not re.fullmatch(r"--?[A-Za-z][A-Za-z0-9-]{0,40}", sessions["extra_dir_option"]):
        raise AdapterError(f"{name}: sessions.extra_dir_option must be an option (\"--add-dir\")")
    if "reader" in sessions and sessions["reader"] not in READERS:
        raise AdapterError(f"{name}: sessions.reader “{sessions['reader']}” is not one the app has "
                           f"({', '.join(READERS)})")
    if data.get("update", {}).get("latest", "") not in ("", *LATEST):
        raise AdapterError(f"{name}: update.latest “{data['update']['latest']}” is not one the app has")
    if "skills" in data:
        _check(data["skills"], SKILLS, f"{name}: skills", REQUIRED["skills"])
        if isinstance(data["skills"].get("listed"), dict):
            _check(data["skills"]["listed"], LISTED, f"{name}: skills.listed", REQUIRED["listed"])
            if data["skills"]["listed"]["format"] not in ("json", "toml"):
                raise AdapterError(f"{name}: skills.listed.format must be json or toml")
    _check(data.get("mcp", {}), MCP, f"{name}: mcp")
    if "local_llm" in data:
        _check(data["local_llm"], LOCAL_LLM, f"{name}: local_llm", ("files",))
    if data.get("usage", "") not in ("", *USAGE):
        raise AdapterError(f"{name}: usage “{data['usage']}” is not one the app has")
    if "login_status" in data:
        _check(data["login_status"], LOGIN_STATUS, f"{name}: login_status", REQUIRED["login_status"])
    # Every command the app runs from these facts is the agent's own program, plain words: an add-on's
    # data never names another program (no shell, no other tool).
    own = (data["command"],)
    access = data.get("access", {}) if isinstance(data.get("access"), dict) else {}
    commands = {"login_status.argv": (data.get("login_status") or {}).get("argv"), "access.logout": access.get("logout"),
                "access.key.stdin": (access.get("key") or {}).get("stdin") if isinstance(access.get("key"), dict) else None,
                "update.self": (data.get("update") or {}).get("self") if isinstance(data.get("update"), dict) else None}
    for i, login in enumerate(access.get("logins", []) if isinstance(access.get("logins"), list) else []):
        commands[f"access.logins[{i}].argv"] = login.get("argv") if isinstance(login, dict) else None
    for field, argv in commands.items():
        if argv is not None and not harnesses.configure_ok(argv, own):
            raise AdapterError(f"{name}: {field} must start with “{data['command']}”, plain words")
    if data.get("installer", "") not in ("", *INSTALLERS):
        raise AdapterError(f"{name}: installer “{data['installer']}” is not one the app has")
    if "access" in data:
        access = data["access"]
        _check(access, ACCESS, f"{name}: access", REQUIRED["access"])
        for i, login in enumerate(access.get("logins", [])):
            _check(login, LOGIN, f"{name}: access.logins[{i}]", REQUIRED["login"])
        if "key" in access:
            _check(access["key"], KEY, f"{name}: access.key", REQUIRED["key"])
    if "security" in data:
        security = data["security"]
        _check(security, SECURITY, f"{name}: security", () if security.get("hook") else REQUIRED["security"])
        if not security.get("hook") and security["format"] not in FORMATS:
            raise AdapterError(f"{name}: security.format must be one of {', '.join(FORMATS)}")
        for i, setting in enumerate(security.get("settings", [])):
            where = f"{name}: security.settings[{i}]"
            _check(setting, SETTING, where, REQUIRED["setting"])
            if "warn" in setting:
                _check(setting["warn"], WARN, f"{where}.warn", ("title", "explain", "fix"))
            for j, choice in enumerate(setting["choices"]):
                _check(choice, CHOICE, f"{where}.choices[{j}]", REQUIRED["choice"])
                if ("value" in choice) == bool(choice.get("unset")):
                    raise AdapterError(f"{where}.choices[{j}]: needs either “value” or “unset = true”")
                if not 0 <= choice.get("risk", 1) <= 3:
                    raise AdapterError(f"{where}.choices[{j}].risk: 0 (safe) to 3 (high)")
        for i, rule in enumerate(security.get("rules", [])):
            _check(rule, RULE, f"{name}: security.rules[{i}]", REQUIRED["rule"])


# --- turning facts into a Harness ----------------------------------------------------------------

def _icon(text: str) -> str:
    """"U+F06C4" → the glyph (a file holds no private-use characters, which do not show in editors)."""
    if text.upper().startswith("U+"):
        try:
            return chr(int(text[2:], 16))
        except ValueError:
            raise AdapterError(f"icon “{text}” is not a code point") from None
    return text


def _way(way: dict) -> Way:
    return Way(way["kind"], spec=way.get("spec", ""), tool=way.get("tool", ""), argv=tuple(way.get("argv", ())),
               sudo=way.get("sudo", False), packages=tuple(tuple(p) for p in way.get("packages", ())),
               url=way.get("url", ""), note=way.get("note", ""), update=tuple(way.get("update", ())))


def _plan_limits(facts: dict) -> tuple:
    store = facts.get("store")
    return (facts["rpc"], tuple(facts["argv"]), facts.get("home_env", ""),
            (store["file"], store["format"], store["key"], store.get("files", "")) if store else ())


def _access(facts: dict):
    """access() as the Python adapters have it: built when asked, texts translated then."""
    def access():
        from agent_status import Access
        from signin import KeyStep, Login
        key = facts.get("key")
        how = facts["how"]
        if how == "Nothing: it runs models on this computer":
            how = "Nothing: it uses LM Studio's model server"
        return Access(_(how), facts.get("login", ""), tuple(facts.get("files", ())),
                      tuple(facts.get("env", ())), local_ok=facts.get("local_ok", False),
                      per_token=facts.get("per_token", False),
                      extra_file=facts.get("extra_file", ""), extra_key=facts.get("extra_key", ""),
                      extra_url=facts.get("extra_url", ""),
                      logins=tuple(Login(_(login["label"]), tuple(login["argv"]),
                                         _(login["note"]) if login.get("note") else "")
                                   for login in facts.get("logins", ())),
                      key=KeyStep(key["var"], key.get("url", ""), tuple(key.get("stdin", ())),
                                  key.get("env_file", "")) if key else None)
    return access


def _security(facts: dict):
    """security(report) from the declared settings: the file is read as its format says, every
    setting's current value looked up by its dotted key."""
    def security(report):
        from agent_security import HOME, Choice, Setting, _dig, _json_file, _read, _strs, _yaml_value
        fmt = facts["format"]
        path = HOME / facts["file"].removeprefix("~/")
        if fmt == "json":
            data = _json_file(path)
            current = lambda key: _dig(data, key)
        elif fmt == "toml":
            try:
                data = tomllib.loads(_read(path) or "")
            except tomllib.TOMLDecodeError:
                data = {}
            current = lambda key: _dig(data, key)
        else:
            text = _read(path) or ""
            current = lambda key: _yaml_value(text, key)
        report.files.append(path)
        if facts.get("note"):
            report.note = _(facts["note"])
        kinds = {"list": list, "text": str, "bool": bool}
        for s in facts.get("settings", ()):
            choices = [Choice(None if c.get("unset") else c["value"], _(c["label"]), _(c["explain"]),
                              c.get("risk", 1)) for c in s["choices"]]
            value = current(s["key"])
            if "current_if" in s and not isinstance(value, kinds[s["current_if"]]):
                value = None                  # e.g. Pi's tools: only a list counts as set
            warn = s.get("warn")
            report.settings.append(Setting(s["key"], _(s["title"]), _(s["explain"]), choices, value,
                                           s.get("default"), path, fmt, tuple(s.get("terms", ())),
                                           s.get("editable", True), s.get("recommended"),
                                           (_(warn["title"]), _(warn["explain"]), _(warn["fix"])) if warn else ()))
        for rule in facts.get("rules", ()):
            value = current(rule["key"])
            if "keys_where" in rule:          # e.g. Codex: the projects whose trust_level is "trusted"
                wanted = rule["keys_where"]
                value = [k for k, v in (value if isinstance(value, dict) else {}).items()
                         if isinstance(v, dict) and all(v.get(f) == x for f, x in wanted.items())]
            entries = _strs(value)
            if not entries and "also" in rule:   # e.g. Copilot: a managed file holds the list instead
                entries = _strs(_dig(_json_file(HOME / rule["also"].removeprefix("~/")), rule["key"]))
            if entries:
                report.rules.append((_(rule["title"]), rule["key"], entries))
    return security


def _listed(facts: dict):
    """listed() -> the extra skill folders a settings file lists (None when it lists none); a
    broken TOML file raises, as skills_ctl expects of listed()."""
    def listed():
        import connect
        import skills_ctl
        from agent_security import _dig
        path = skills_ctl.HOME / facts["file"].removeprefix("~/")
        data = skills_ctl._json(path) if facts["format"] == "json" else tomllib.loads(connect._read(path))
        return _dig(data, facts["key"])
    return listed


def _mcp_write(key: str, defaults: dict):
    """write(text, name, item) for an agent that needs some top-level keys in its MCP file
    (Muse refuses one without schema_version): the usual JSON edit, then those keys first."""
    def write(text: str, name: str, item):
        import connect
        import mcp_ctl
        new_text = mcp_ctl._json_text(text, key, name, item)
        data = connect._json(new_text)
        missing = {k: v for k, v in defaults.items() if k not in data}
        return connect._dump({**missing, **data}) if missing else new_text
    return write


def _installer(name: str):
    def installer():
        import importlib
        module, cls = INSTALLERS[name]
        return getattr(importlib.import_module(module), cls)()
    return installer


def harness(data: dict, name: str = "adapter", hooks=None) -> Harness:
    """The Harness of a checked adapter file; hooks: its hook functions (a module), where it says "hook".
    Its ask, research and project tables are left out when they would put the prompt into argv
    (argv_prompt_tables: an add-on signed before 2.3.5); Harness.refused names them."""
    refused = tuple(argv_prompt_tables(data))
    data = without_argv_prompts(data)
    check(data, name)

    def hook(function: str) -> Callable:
        found = getattr(hooks, function, None) if hooks is not None else None
        if not callable(found):
            raise AdapterError(f"{name}: needs the hook {function}() (adapters/<command>.py, in an add-on hooks.py)")
        return found

    sessions = None
    facts = data.get("sessions", {})
    if "reader" in facts or facts.get("hook"):
        collect = ref(*READERS[facts["reader"]]) if "reader" in facts else hook("sessions")
        note_text, note_args = facts.get("note", ""), facts.get("note_args", [])
        sessions = Sessions(collect, lambda: _(note_text).format(*note_args) if note_text else "")
    update = data.get("update", {})
    skills = data.get("skills")
    mcp = data.get("mcp")
    llm = data.get("local_llm")
    security = data.get("security")
    simple = {key: data[key] for key in ("label", "full_name", "icon_font", "spec", "package", "package_only",
                                         "own_install_counts", "short_version", "offered", "short_model_flag",
                                         "fixed_provider", "self_served", "homepage") if key in data}
    if skills:
        listed = skills.get("listed")
        skills = Skills(tuple(skills["dirs"]), skills["own"], settings_list=skills.get("settings_list", False),
                        listed=hook("skills_listed") if listed == "hook" else _listed(listed) if listed else None,
                        settings_file=skills.get("settings_file", ""),
                        write=hook("skills_write") if skills.get("write") == "hook" else None)
    if mcp:
        write = hook("mcp_write") if mcp.get("write") == "hook" else \
            _mcp_write(mcp.get("key", "mcpServers"), mcp["defaults"]) if "defaults" in mcp else None
        mcp = Mcp(**{k: mcp[k] for k in ("path", "format", "key", "shape", "in_app") if k in mcp},
                  read=hook("mcp_read") if mcp.get("read") == "hook" else None, write=write,
                  native=hook("mcp_native") if mcp.get("native") == "hook" else None)
    if llm:
        llm = LocalLlm(tuple(llm["files"]), hook("local_llm_connected"), hook("local_llm_active"),
                       hook("local_llm_transform"))
    details = data.get("details", {})
    details_dir = details.get("dir", "") if details.get("reader") and not details.get("hook") else ""
    if details.get("hook"):
        details = hook("details")
    elif details.get("reader"):
        read = ref(*DETAIL_READERS[details["reader"]])
        folder = details.get("dir", "")
        details = (lambda d, read=read, folder=folder: read(folder, d)) if folder else read
    else:
        details = None
    models = data.get("models", {})
    if models.get("hook"):
        models = (hook("models_choices"), hook("models_plan"))
    elif models.get("reader"):
        module, choices, plan = MODEL_READERS[models["reader"]]
        models = (ref(module, choices), ref(module, plan))
    else:
        models = None
    security = security or {}
    return Harness(
        data["command"], data["name"], sessions=sessions, icon=_icon(data.get("icon", "")),
        access=_access(data["access"]) if "access" in data else None,
        security=(hook("security") if security.get("hook") else _security(security)) if security else None,
        sandbox_setting=security.get("sandbox", ""), asks_setting=security.get("asks", ""),
        home=data.get("home", ""), activity=tuple(data.get("activity", ())), details=details, details_dir=details_dir,
        install_marks=tuple(data.get("install_marks", ())),
        program_dir=data.get("program_dir", ""), web_search=data.get("web_search", False),
        chat_app=data.get("chat_app", False), herdr=data.get("herdr", ""), start=tuple(data.get("start", ())),
        logout=tuple(data.get("access", {}).get("logout", ())),
        refused=refused,
        research=tuple(data["research"]["argv"]) if "research" in data else (),
        research_output=data["research"].get("output", "text") if "research" in data else "text",
        task=tuple(data["task"]["argv"]) if "task" in data else (),
        rewrite=tuple(data["rewrite"]["argv"]) if "rewrite" in data else (), models=models,
        closed=(tuple(data["closed"].get("background", ())), tuple(data["closed"].get("task", ())),
                tuple(data["closed"].get("mcp_off", ())), data["closed"].get("home_env", "")) if "closed" in data else (),
        tools_setting=(data["tools"]["file"], data["tools"]["key"]) if "tools" in data else (),
        replies=(data["replies"]["folder"], data["replies"].get("depth", 1), data["replies"]["format"],
                 tuple(sorted(data["replies"].get("contexts", {}).items()))) if "replies" in data else (),
        subagents=(data["subagents"]["format"], data["subagents"]["path"]) if "subagents" in data else (),
        plan_limits=_plan_limits(data["plan_limits"]) if "plan_limits" in data else (),
        acp={
            "argv": tuple(data["acp"]["argv"]),
            **({"companion": data["acp"]["companion"]} if "companion" in data["acp"] else {}),
            "protocol_version": data["acp"].get("protocol_version", 1),
            "capabilities": {k: bool(v) for k, v in data["acp"].get("capabilities", {}).items()},
            **({"project_enforced": bool(data["acp"]["project_enforced"])}
               if "project_enforced" in data["acp"] else {}),
        } if "acp" in data else {},
        project=json.dumps(data["project"], sort_keys=True, ensure_ascii=False) if "project" in data else "",
        session_files=data.get("sessions", {}).get("reader", ""),
        activity_reader=data.get("sessions", {}).get("activity_reader", ""),
        activity_dir=data.get("sessions", {}).get("activity_dir", ""),
        extra_dir_option=data.get("sessions", {}).get("extra_dir_option", ""),
        usage=ref(*USAGE[data["usage"]]) if "usage" in data else None,
        local_llm=llm, skills=skills, mcp=mcp,
        login_status=(tuple(data["login_status"]["argv"]), data["login_status"]["no"], data["login_status"]["yes"])
        if "login_status" in data else None,
        installer=_installer(data["installer"]) if "installer" in data else None,
        self_update=tuple(update.get("self", ())),
        latest=ref(*LATEST[update["latest"]]) if update.get("latest") else None,
        install=tuple(_way(w) for w in data.get("install", ())),
        ask=tuple(data["ask"]["argv"]) if "ask" in data else (),
        ask_stdin=stdin_mode(data["ask"]) or False if "ask" in data else False,
        games=tuple(data["ask"].get("games", ())) if "ask" in data else (),
        effort=tuple((level, tuple(args)) for level, args in data["ask"].get("effort", {}).items())
        if "ask" in data else (),
        configure=tuple(harnesses.Configure(_(c["label"]), tuple(c["argv"]), _(c["note"]) if c.get("note") else "")
                        for c in data.get("configure", ())),
        data=tuple(data.get("data", ())), **simple)


def hooks_from(source: bytes, name: str):
    """A hook file's functions, from its bytes (an add-on's verified hooks.py; never read again)."""
    module = types.ModuleType(f"adapter_hooks_{name.replace('-', '_')}")
    module.__file__ = name
    exec(compile(source, name, "exec"), module.__dict__)
    return module


def hooks_module(command: str):
    """adapters/<command>.py of a built-in adapter, or None (tests reach its readers this way).
    Only a name that is exactly one of the hook modules listed in adapters/ is loaded: the command
    comes from an add-on's data, and no path is ever built from it."""
    if not isinstance(command, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", command):
        return None
    built_in = {p.name: p for p in ADAPTERS.glob("*.py") if p.parent == ADAPTERS}
    path = built_in.get(f"{command}.py")
    if path is None or not path.is_file() or path.is_symlink():
        return None
    spec = importlib.util.spec_from_file_location(f"adapter_hooks_{command.replace('-', '_')}", path)
    assert spec is not None             # a .py file always has a loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load(path: Path) -> Harness:
    """adapters/<command>.toml (and its hooks, adapters/<command>.py) → its Harness (AdapterError with
    the reason when it cannot be used)."""
    import ai_core
    if path.name in ('auth.json', '.credentials.json', 'credentials.json'):
        raise AdapterError('Credential files are not adapters')
    fd = ai_core.open_regular(path, follow=False)
    try:
        if os.fstat(fd).st_uid not in (0, os.getuid()):
            raise AdapterError('Adapter owner unavailable')
        with os.fdopen(fd, 'rb', closefd=False) as handle:
            raw = handle.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise AdapterError(f"{path.name}: larger than {MAX_BYTES // 1024} KiB")
    finally:
        os.close(fd)
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise AdapterError(f"{path.name}: {error}") from None
    return harness(data, path.name, hooks_module(path.stem))
