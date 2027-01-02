# Vendored from ~/Projects/omarchy-plugin-ai (vendor.py): do not edit here.
"""plugin_ai: let an installed AI agent (Claude Code, Codex, pi, Hermes, Copilot …) or a model server
on a loopback port (llama-server, Ollama, LM Studio) do small jobs for a plugin, and keep one log of those jobs and
their tokens for all of Uwe Bruckhaus's plugins.

Shared, vendored copy: the source is ~/Projects/omarchy-plugin-ai/plugin_ai.py; `vendor.py <plugin
folder>` copies it into a plugin. Python standard library only, no GTK: a plugin's helper script,
its QML backend or its GTK popup can all use it. API version in API; bump it when the API changes
(new functions only: what API 1 offered stays as it was).

What a plugin can do with it:
- API 1, online agents with web look-ups (Claude Code, Codex):
  - available() / choose(preferred): the installed agents that can do look-ups;
  - look_up(agent, prompt, schema, plugin=, task=): one web look-up (the web and nothing else: no
    shell, no files), the answer as text, with its tokens recorded; the prompt goes on the agent's
    stdin, never into its argv (API 4);
  - task_argv(agent, prompt): the agent started with a first prompt, for a terminal the user watches
    (it asks before each step itself); record_task() notes that it was started. The prompt waits in
    a private file (0600 in a 0700 folder); argv only names it (API 4);
- API 4, no prompt in argv: every local account can read a process's arguments
  (/proc/<pid>/cmdline), so no prompt text is ever put there. write_prompt_file() /
  write_private_file() / delete_prompt_file() / prune_prompt_files() / prompt_dir() / task_dir():
  private prompt files for agents that cannot read stdin; shows_prompt() and fill_prompt_file() for
  argv templates with "{prompt_file}" / "{prompt_file_instruction}";
- API 2/3, Ask AI with every installed helper (the Maprisma helper catalog and model servers):
  - helpers(): every installed agent (claude, codex, agy, cursor-agent, copilot, grok, hermes, omp,
    openclaw, pi) and every model of a loopback server (llama-server :8080, Ollama :11434, LM Studio
    :1234), each with ready/note, kind ("agent"/"local"/"ollama": id kinds only), tokens and local
    (the model-server tier, see is_local());
  - No promise where a question ends up: every helper, a model server on a loopback port included,
    may pass it on (an agent to its provider, a server or a proxy behind the port to a cloud model),
    and this module cannot check that. destination(helper) names where a send goes (the helper, and
    a model server's address), forwarding_warning() / FORWARDING_WARNING says the rest; a plugin shows
    both before every send, always (API 3);
  - is_local(helper_id) (= is_first_tier()): a llama-server or LM Studio id, the first tier of the
    optional "model servers first" order. An ordering helper only: it promises nothing;
  - choose_helper(preferred): the preferred helper when it is ready, else None (never another one);
    helper_tier() / automatic_order() / automatic_helper(): one optional "model servers first" order
    (llama-server and LM Studio, then Ollama, AI agents last) for plugins without their own;
  - ask(helper_id, prompt, schema=, plugin=, task=, approved=): one answer without tools
    (web=True: web search for the agents that can), cancellable; approved: the helper ids the user
    explicitly approved for this (private) data, anything else fails before it is sent (API 3); a
    model server gets exactly one request (no retry, no second weaker request) over loopback HTTP
    only, after checking that the listening socket belongs to this user or a system service; Ollama
    is never started for an ask; release_local() unloads the models an ask loaded itself;
- API 5, bound to who answers and to what a helper can do:
  - every request to a model server is checked on the connection itself, after connect() and before
    the first byte: the socket that accepted it (/proc/net/tcp(6), accepting_owners()) belongs to
    this user or a system service; local_http(own_only=True) (and check_peer(own_only=True),
    port_is_trusted(own_only=True)): to this user only, no system service either. Whoever listens
    on the port at send time is checked, not a listener seen earlier;
  - private data (ask(approved=…)) never goes to a model server: what answers on a loopback port
    (llama-server, an ssh -L or container forward, a proxy to a cloud model) cannot be identified
    beyond its account, so a consent could only ever name the address. ask() refuses it with
    NOT_APPROVED_ERROR before anything is sent; takes_private_data(helper_id) tells a plugin not to
    offer that consent for a server model;
  - ask(external=True): the prompt carries text from third parties (web pages, programme guides,
    station metadata …). Only helpers without tools take it: model servers and the agents whose argv
    switches off every tool and MCP server (HelperFacts.sealed, Helper.sealed); any other agent, and
    web=True, fail with TOOLS_ERROR before anything runs;
- runs() / totals() / per_day(): what was done, its results and tokens (Smart Check in AI Agents
  Map shows all plugins' runs).

Nothing an agent or a model answers is ever run by this module: a plugin checks the answer
(first_json(), its own rules) before it shows or uses it. Agents start from an argv list (never a
shell), with a minimal environment (no other provider's key, no agent-session variables).
"""

from __future__ import annotations

import datetime as dt
import fcntl
import ipaddress
import json
import math
import os
import re
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

API = 5
MAX_RUNS = 500
MAX_ANSWER = 512 * 1024
MAX_LOG = 2 * 1024 * 1024        # the run log (500 short runs are far below this)
TIMEOUT = 600
OUTPUTS = ("text", "claude-json", "codex-jsonl", "agy-stream-json")
STDIN_FORMATS = ("text", "agy-stream-json")   # how the prompt is written to a helper's stdin


# Placeholders of an argv template. "{prompt}" (the text itself) is never filled into argv since API 4:
# every local account can read a process's arguments in /proc/<pid>/cmdline. A look-up's prompt goes on
# its stdin; a task's (its stdin is the terminal) waits in a private file that "{prompt_file}" (its path)
# or "{prompt_file_instruction}" (a fixed sentence naming it) points to.
PROMPT, PROMPT_FILE, PROMPT_FILE_INSTRUCTION = "{prompt}", "{prompt_file}", "{prompt_file_instruction}"
PROMPT_FILES = (PROMPT_FILE, PROMPT_FILE_INSTRUCTION)


@dataclass(frozen=True)
class AgentFacts:
    name: str
    research: tuple          # argv of a look-up: "{schema}" (a JSON schema file) where it goes; the prompt
                             # goes on stdin (an argv with "{prompt}" or a prompt file is refused, API 4)
    output: str              # how the answer and its tokens come back (OUTPUTS)
    task: tuple = ()         # argv: started with "{prompt_file_instruction}" or "{prompt_file}" once, as a
                             # word of its own ("{prompt}" of older facts: the instruction, never the text)


# The agents every plugin knows; AI Agents Map passes its own adapters' facts instead (facts=).
# claude -p without a prompt argument reads it from stdin; codex exec reads stdin for "-" (`--help`).
AGENTS = {
    "claude": AgentFacts(
        "Claude Code",
        ("claude", "-p", "--tools", "WebSearch", "WebFetch", "--allowedTools", "WebSearch", "WebFetch",
         "--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands", "--output-format", "json"),
        "claude-json", ("claude", PROMPT_FILE_INSTRUCTION)),
    "codex": AgentFacts(
        "Codex",
        ("codex", "--search", "exec", "--sandbox", "read-only", "--skip-git-repo-check", "--json", "--output-schema",
         "{schema}", "-"),
        "codex-jsonl", ("codex", PROMPT_FILE_INSTRUCTION)),
}

# Variables an agent session sets for what runs inside it: a look-up started from inside one must
# not look like part of it (Claude Code stops saving transcripts; mise prints a line per update).
SESSION_VARS = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "AI_AGENT", "CODEX_THREAD_ID", "CODEX_SANDBOX",
                "CODEX_CI", "OPENCODE", "OPENCODE_PID", "PI_CODING_AGENT", "GEMINI_CLI")


def log_file() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(state) / "omarchy-plugin-ai/runs.json"


# --- which agent ---------------------------------------------------------------------------------

def available(facts: dict | None = None) -> list[str]:
    """The agents (commands) on PATH that can do look-ups, in the facts' order."""
    facts = AGENTS if facts is None else facts
    return [c for c, f in facts.items() if f.research and shutil.which(c)]


def choose(preferred: str = "", facts: dict | None = None) -> str | None:
    """The preferred agent when it is there, else the first one that is."""
    found = available(facts)
    return preferred if preferred in found else (found[0] if found else None)


def name_of(agent: str, facts: dict | None = None) -> str:
    f = (AGENTS if facts is None else facts).get(agent)
    return f.name if f else agent


# --- one look-up ---------------------------------------------------------------------------------

@dataclass
class Usage:
    input: int = 0           # tokens read, cache writes included
    cached: int = 0          # tokens read from the cache (cheaper)
    output: int = 0
    cost: float | None = None    # USD at API prices, when the agent says

    @property
    def total(self) -> int:
        return self.input + self.cached + self.output


def _int(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _cost(value) -> float | None:
    """A cost in USD as a finite float >= 0, else None (NaN, infinity, huge ints, bools, text)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _scrub(text: str) -> str:
    """text without lone UTF-16 surrogates (JSON "\\ud800" decodes to one): they would make every
    later .encode("utf-8") fail."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _clean_text(text: str) -> str:
    """text without NULs and lone surrogates (e.g. a non-UTF-8 file name decoded with surrogateescape),
    so it always encodes as UTF-8 (each surrogate becomes "?")."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def parse_output(kind: str, text: str) -> tuple[str, Usage | None]:
    """(answer text, token use or None) from what the agent printed; answer and error text never hold
    a lone surrogate."""
    try:
        answer, usage = _parse_output(kind, text)
    except RuntimeError as error:
        raise RuntimeError(_scrub(str(error))) from None
    return _scrub(answer), usage


def _parse_output(kind: str, text: str) -> tuple[str, Usage | None]:
    if kind == "claude-json":
        data = None
        for chunk in [text.strip()] + text.strip().splitlines()[::-1]:
            try:
                value = json.loads(chunk)
            except (ValueError, RecursionError):
                continue
            if isinstance(value, dict) and value.get("type") == "result":
                data = value
                break
        if data is None:
            raise ValueError("no answer")
        if data.get("is_error"):
            raise RuntimeError(str(data.get("result") or data.get("subtype") or "failed")[:200])
        used = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        cost = data.get("total_cost_usd")
        return str(data.get("result") or ""), Usage(
            input=_int(used.get("input_tokens")) + _int(used.get("cache_creation_input_tokens")),
            cached=_int(used.get("cache_read_input_tokens")), output=_int(used.get("output_tokens")),
            cost=_cost(cost))
    if kind == "agy-stream-json":
        for line in text.split("\n")[::-1]:         # NDJSON: LF only (U+0085/U+2028 may sit inside a string)
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict) or event.get("event") != "result":
                continue
            result = event.get("result") if isinstance(event.get("result"), dict) else {}
            if result.get("status") != "SUCCESS":
                raise RuntimeError(str(result.get("error") or result.get("status") or "failed")[:200])
            used = result.get("usage") if isinstance(result.get("usage"), dict) else {}
            cached = _int(used.get("cache_read_tokens"))
            response = result.get("response")
            return response if isinstance(response, str) else "", Usage(
                input=max(0, _int(used.get("input_tokens")) - cached), cached=cached,
                output=_int(used.get("output_tokens")))     # (its thinking tokens are counted in there)
        raise ValueError("no answer")
    if kind == "codex-jsonl":
        answer, usage, seen = "", Usage(), False
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict):
                continue
            item = event.get("item") if isinstance(event.get("item"), dict) else {}
            if event.get("type") == "item.completed" and item.get("type") == "agent_message":
                answer = str(item.get("text") or "")
            elif event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
                used, seen = event["usage"], True
                cached = _int(used.get("cached_input_tokens"))
                usage.cached += cached
                usage.input += max(0, _int(used.get("input_tokens")) - cached)    # input counts the cached too
                usage.output += _int(used.get("output_tokens"))
            elif event.get("type") in ("error", "turn.failed"):
                error = event.get("error") if isinstance(event.get("error"), dict) else event
                raise RuntimeError(str(error.get("message") or "failed")[:200])
        return answer, usage if seen else None
    return text, None


def clean_env(environ=None) -> dict:
    env = dict(os.environ if environ is None else environ)
    for name in list(env):
        if name in SESSION_VARS or name.startswith("CLAUDE_CODE_"):
            del env[name]
    return env


def _feed(pipe, data: bytes) -> None:
    """Write data to a child's stdin and close it (a child that stops reading ends the write)."""
    try:
        pipe.write(data)
    except (BrokenPipeError, OSError, ValueError):
        pass
    finally:
        try:
            pipe.close()
        except (BrokenPipeError, OSError, ValueError):
            pass


def run_bounded(argv: list[str], max_bytes: int = MAX_ANSWER, timeout: float = TIMEOUT, cwd: str | None = None,
                env: dict | None = None, stdin: bytes | None = None) -> tuple[bytes, bool]:
    """argv (no shell), its output up to max_bytes, within one deadline; (output, ended with 0).
    stdin: bytes written to its stdin (the prompt: never in argv), else it reads nothing."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            cwd=cwd, env=env if env is not None else clean_env(), start_new_session=True)
    if stdin is not None:
        threading.Thread(target=_feed, args=(proc.stdin, bytes(stdin)), daemon=True).start()
    out, deadline = bytearray(), time.monotonic() + timeout
    os.set_blocking(proc.stdout.fileno(), False)
    try:
        while True:
            try:
                chunk = proc.stdout.read(65536)
            except BlockingIOError:
                chunk = None
            if chunk:
                out += chunk[:max(0, max_bytes - len(out))]
            elif chunk == b"" and proc.poll() is not None:
                break
            if time.monotonic() > deadline:
                raise subprocess.TimeoutExpired(argv, timeout)
            if not chunk:
                time.sleep(0.05)
        return bytes(out), proc.returncode == 0
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)   # its own session: the whole group
            except OSError:
                proc.kill()
            proc.wait()
        proc.stdout.close()


def look_up_argv(argv, output: str, *, plugin: str, task: str, agent: str, run=None, cwd: str | None = None,
                 result_of=None, stdin: bytes | None = None) -> str:
    """Run a look-up command (argv as the agent's facts give it, filled in) and return its answer;
    the run, its tokens and its result (result_of(answer) -> short text) are recorded, ok or not.
    stdin: the prompt for the agent's stdin (passed to run as stdin=, only when given)."""
    usage, ok, result = None, False, ""
    try:
        more = {} if stdin is None else {"stdin": stdin}
        out, done = (run or run_bounded)(list(argv), max_bytes=MAX_ANSWER, timeout=TIMEOUT, cwd=cwd, **more)
        text = out.decode("utf-8", "replace")
        answer, usage = parse_output(output, text)
        if not done:
            raise RuntimeError((answer or text).strip()[-200:] or "no answer")
        ok = True
        if result_of is not None:
            try:
                result = str(result_of(answer) or "")
            except Exception as error:      # the answer did not hold up: the run counts as failed
                ok, result = False, str(error)[:120]
                raise
        return answer
    except Exception as error:
        result = result or str(error)[:120]
        raise
    finally:
        record(plugin, task, agent, usage, ok, result)


def shows_prompt(argv) -> bool:
    """argv would carry a prompt or a prompt file: "{prompt}" anywhere, or a prompt-file placeholder."""
    return any(PROMPT in a or any(f in a for f in PROMPT_FILES) for a in argv)


def look_up(agent: str, prompt: str, schema: dict, *, plugin: str, task: str, facts: dict | None = None,
            run=None, result_of=None) -> str:
    """One web look-up by `agent` for `plugin` (its `task`, a short id such as "updates"). The prompt
    goes on the agent's stdin (NULs dropped), never into its argv: facts whose research argv would
    carry it raise ValueError before anything runs (API 4). A custom run gets stdin= as well."""
    f = (AGENTS if facts is None else facts)[agent]
    if not f.research or shows_prompt(f.research):
        raise ValueError("The look-up would show its prompt")
    with tempfile.TemporaryDirectory(prefix="plugin-ai-") as work:
        schema_file = Path(work) / "schema.json"
        schema_file.write_text(json.dumps(schema))
        binary = shutil.which(agent) or agent
        argv = [binary] + [str(schema_file) if a == "{schema}" else a for a in f.research[1:]]
        return look_up_argv(argv, f.output, plugin=plugin, task=task, agent=agent, run=run, cwd=work,
                            result_of=result_of, stdin=_clean_text(prompt).encode("utf-8"))


FIRST_JSON_TRIES = 256   # "{" positions first_json() tries at most (each try may read the whole text)


def first_json(text: str, key: str) -> dict:
    """The first JSON object in text that has `key` (agents wrap JSON in prose or code fences).

    Bounded for hostile replies: at most FIRST_JSON_TRIES starting points, and JSON nested too deeply
    for the decoder (RecursionError) ends the search; both raise ValueError like any other reply
    without a usable answer."""
    decoder = json.JSONDecoder()
    start = text.find("{")
    tries = 0
    while start != -1 and tries < FIRST_JSON_TRIES:
        tries += 1
        try:
            value, _end = decoder.raw_decode(text, start)
            if isinstance(value, dict) and key in value:
                return value
        except RecursionError:
            # every "{" inside is nested just as deeply: retrying each of them is quadratic
            break
        except ValueError:
            pass
        start = text.find("{", start + 1)
    raise ValueError("no JSON answer")


# --- a task in a terminal ------------------------------------------------------------------------

TASK_PLACEHOLDERS = (PROMPT, *PROMPT_FILES)


def task_argv(agent: str, prompt: str, facts: dict | None = None, *, prompt_file=None) -> list[str] | None:
    """The agent started with `prompt` as its first message, or None (no task fact, not installed, or
    a task argv without exactly one placeholder as a word of its own). The prompt is never in argv
    (API 4): it waits in a private file, `prompt_file` when the caller wrote it already (e.g. with
    write_private_file()), else a new one in task_dir() (0600, 0700 folder, removed a day later by
    the next task); argv holds its path ("{prompt_file}") or the sentence naming it
    ("{prompt_file_instruction}", and "{prompt}" of older facts)."""
    f = (AGENTS if facts is None else facts).get(agent)
    binary = shutil.which(agent)
    if f is None or not f.task or binary is None:
        return None
    words = f.task[1:]
    if sum(a in TASK_PLACEHOLDERS for a in words) != 1 \
            or any(a not in TASK_PLACEHOLDERS and any(p in a for p in TASK_PLACEHOLDERS) for a in words):
        return None
    path = str(prompt_file) if prompt_file is not None else str(write_prompt_file(prompt, task_dir()))
    return [binary] + fill_prompt_file([PROMPT_FILE_INSTRUCTION if a == PROMPT else a for a in words], path)


def record_task(plugin: str, task: str, agent: str, result: str = "started") -> None:
    """A task given to an agent in a terminal: its tokens are its own session's (not known here)."""
    record(plugin, task, agent, None, True, result, kind="task")


# --- private prompt files (API 4) ----------------------------------------------------------------

PROMPT_FILE_AGE = 24 * 3600      # a prompt file left behind (a run that never ended, a task) goes after a day


def prompt_file_instruction(path) -> str:
    """The fixed sentence a "{prompt_file_instruction}" becomes: no word of the prompt, only where it is."""
    return f"Your task is in {path}. Read that file and follow it."


def fill_prompt_file(argv, path) -> list[str]:
    """argv with "{prompt_file}" and "{prompt_file_instruction}" filled in for the file at path."""
    return [str(path) if a == PROMPT_FILE else prompt_file_instruction(path) if a == PROMPT_FILE_INSTRUCTION
            else a for a in argv]


def _dir_path(path) -> str:
    """path without a trailing "/": with one, lstat() and O_NOFOLLOW would follow a link."""
    return os.fspath(Path(path))


def _private_dir_ok(path: str) -> bool:
    try:
        st = os.lstat(_dir_path(path))
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == 0o700


def prompt_dir(environ=None, *, app: str = "omarchy-plugin-ai", fallback=None) -> Path:
    """Where private prompt files of runs without a terminal wait: $XDG_RUNTIME_DIR/<app>/prompts when
    that runtime folder is a real 0700 folder of this account (tmpfs, gone at logout), else fallback
    (an app's private state folder), else ($XDG_STATE_HOME or ~/.local/state)/omarchy-plugin-ai/prompts."""
    env = os.environ if environ is None else environ
    runtime = env.get("XDG_RUNTIME_DIR") or ""
    if os.path.isabs(runtime) and _private_dir_ok(runtime) and app and "/" not in app and app not in (".", ".."):
        return Path(runtime) / app / "prompts"
    if fallback is not None:
        return Path(fallback)
    state = env.get("XDG_STATE_HOME") or ""
    state = state if os.path.isabs(state) else str(Path.home() / ".local/state")    # relative: ignored (XDG)
    return Path(state) / "omarchy-plugin-ai/prompts"


def task_dir(environ=None) -> Path:
    """Where a task's prompt file waits for the agent in a terminal: inside the home folder the
    session starts in, so the agent reads it without asking ($XDG_CACHE_HOME or ~/.cache)."""
    env = os.environ if environ is None else environ
    cache = env.get("XDG_CACHE_HOME") or ""
    cache = cache if os.path.isabs(cache) else str(Path.home() / ".cache")          # relative: ignored (XDG)
    return Path(cache) / "omarchy-plugin-ai/tasks"


def pin_private_dir(folder) -> int:
    """folder as a private prompt folder: created 0700 when missing (its parents as they are), never a
    link itself, this account's, made 0700 through its descriptor; that descriptor (the caller closes
    it). Raises OSError otherwise: nothing is written, made 0700 or removed through another folder."""
    folder = _dir_path(folder)
    Path(folder).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.mkdir(folder, 0o700)
    except FileExistsError:
        pass
    before = os.lstat(folder)
    if not stat.S_ISDIR(before.st_mode) or before.st_uid != os.geteuid():
        raise PermissionError(f"Unsafe prompt folder: {folder}")
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        pinned = os.fstat(fd)
        if not stat.S_ISDIR(pinned.st_mode) or pinned.st_uid != os.geteuid() \
                or (pinned.st_dev, pinned.st_ino) != (before.st_dev, before.st_ino):
            raise PermissionError(f"Unsafe prompt folder: {folder}")
        os.fchmod(fd, 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _prune_at(fd: int, age: float = PROMPT_FILE_AGE) -> None:
    """This account's regular .md files older than age in the pinned folder fd, looked at without
    following links and removed through the descriptor."""
    cutoff = time.time() - age
    try:
        names = os.listdir(fd)
    except OSError:
        return
    for name in names:
        if not name.endswith(".md"):
            continue
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_mtime < cutoff:
                os.unlink(name, dir_fd=fd)
        except OSError:
            continue


def write_private_file(folder, name: str, text: str, *, prune: bool = True) -> Path:
    """text (NULs dropped) in a fresh 0600 file `name` in the pinned private folder (pin_private_dir),
    never through a link (O_EXCL | O_NOFOLLOW; one by that name is replaced); old prompt files there
    are pruned first. Its path."""
    if not name or "/" in name or name in (".", ".."):
        raise ValueError("bad prompt file name")
    fd = pin_private_dir(folder)
    try:
        if prune:
            _prune_at(fd)
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass
        out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
        try:
            os.fchmod(out, 0o600)
            data = _clean_text(text).encode("utf-8")
            while data:
                data = data[os.write(out, data):]
        except BaseException:
            os.close(out)
            try:
                os.unlink(name, dir_fd=fd)
            except OSError:
                pass
            raise
        os.close(out)
        return Path(folder) / name
    finally:
        os.close(fd)


def write_prompt_file(prompt: str, folder=None) -> Path:
    """The prompt in a new private file with a random name (0600, never through a link) in folder
    (prompt_dir() when None; pinned, old prompt files pruned first); its path. The caller deletes it
    with delete_prompt_file() when the run has ended."""
    import secrets
    return write_private_file(prompt_dir() if folder is None else folder, secrets.token_hex(16) + ".md", prompt)


def delete_prompt_file(path) -> None:
    """Remove a prompt file of write_prompt_file() (a regular file only; gone already: fine)."""
    if path is None:
        return
    try:
        if stat.S_ISREG(os.lstat(path).st_mode):
            os.unlink(path)
    except OSError:
        pass


def prune_prompt_files(folder, age: float = PROMPT_FILE_AGE) -> None:
    """Prompt files older than age in folder, when it is a real private folder of this account;
    nothing when it is missing or not one."""
    folder = _dir_path(folder)
    try:
        st = os.lstat(folder)
    except OSError:
        return
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        return
    try:
        fd = pin_private_dir(folder)
    except OSError:
        return
    try:
        _prune_at(fd, age)
    finally:
        os.close(fd)


# --- the log -------------------------------------------------------------------------------------

def read_json(path, max_bytes: int = MAX_LOG):
    """A JSON file of this account's own: never through a link, only a regular file, at most
    max_bytes (larger: None). None when it is missing or not JSON."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > max_bytes:
            return None
        data = os.read(fd, max_bytes + 1)
        return None if len(data) > max_bytes else json.loads(data.decode("utf-8", "replace"))
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        os.close(fd)


def runs(path: Path | None = None) -> list[dict]:
    data = read_json(path or log_file())
    found = data.get("runs") if isinstance(data, dict) else None
    return [r for r in found if isinstance(r, dict)] if isinstance(found, list) else []


def record(plugin: str, task: str, agent: str, usage: Usage | None, ok: bool, result: str = "",
           kind: str = "look-up", path: Path | None = None, now: dt.datetime | None = None) -> None:
    """One run in the shared log (owner-only; plugins may write at the same time: a lock)."""
    path = path or log_file()
    entry = {"when": (now or dt.datetime.now()).isoformat(timespec="seconds"), "plugin": plugin, "task": task,
             "agent": agent, "kind": kind, "ok": bool(ok)}
    if result:
        entry["result"] = " ".join(str(result).split())[:160]
    if usage is not None:
        entry.update(input=_int(usage.input), cached=_int(usage.cached), output=_int(usage.output))
        cost = _cost(usage.cost)     # never NaN/inf in the shared log (it would poison every total)
        if cost is not None:
            entry["cost"] = round(cost, 4)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = os.open(path.with_suffix(".lock"),
                       os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
        try:
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                return                       # a FIFO, device or someone else's file: no log entry
            fcntl.flock(lock, fcntl.LOCK_EX)
            kept = (runs(path) + [entry])[-MAX_RUNS:]
            fd, tmp = tempfile.mkstemp(prefix=".runs-", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    os.fchmod(handle.fileno(), 0o600)
                    json.dump({"api": API, "runs": kept}, handle, indent=1)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        finally:
            os.close(lock)
    except OSError:
        pass


@dataclass
class Totals:
    runs: int = 0
    ok: int = 0
    tokens_today: int = 0
    tokens: int = 0              # in the period
    cost: float = 0.0
    unknown: int = 0             # runs whose tokens are not known (tasks, text-only agents)
    last: dict | None = None
    by_agent: dict = field(default_factory=dict)     # agent -> tokens
    by_plugin: dict = field(default_factory=dict)    # plugin -> tokens
    by_task: dict = field(default_factory=dict)      # (plugin, task) -> tokens


def tokens_of(run: dict) -> int | None:
    return _int(run.get("input")) + _int(run.get("cached")) + _int(run.get("output")) if "input" in run else None


def _when(run: dict) -> dt.datetime | None:
    """The run's time as a naive local time (one with an offset is converted: comparing it with
    a naive "now" would raise)."""
    try:
        when = dt.datetime.fromisoformat(str(run.get("when")))
    except ValueError:
        return None
    return when.astimezone().replace(tzinfo=None) if when.tzinfo is not None else when


def totals(all_runs: list[dict], days: int = 30, now: dt.datetime | None = None, **match) -> Totals:
    """The runs of the last `days` that match (agent=, plugin=, task=, kind=)."""
    now = now or dt.datetime.now()
    result = Totals()
    for run in all_runs:
        when = _when(run)
        if when is None or now - when > dt.timedelta(days=days) or any(run.get(k) != v for k, v in match.items()):
            continue
        result.runs += 1
        result.ok += bool(run.get("ok"))
        result.last = run
        tokens = tokens_of(run)
        if tokens is None:
            result.unknown += 1
            continue
        result.tokens += tokens
        result.tokens_today += tokens if when.date() == now.date() else 0
        cost = _cost(run.get("cost"))
        if cost is not None:
            result.cost += cost
        for table, key in ((result.by_agent, run.get("agent")), (result.by_plugin, run.get("plugin")),
                           (result.by_task, (run.get("plugin"), run.get("task")))):
            table[key] = table.get(key, 0) + tokens
    return result


def per_day(all_runs: list[dict], days: int = 14, now: dt.datetime | None = None, **match) -> list[tuple]:
    """[(date, tokens)] for the last `days` days, oldest first."""
    now = now or dt.datetime.now()
    sums = {now.date() - dt.timedelta(days=i): 0 for i in range(days)}
    for run in all_runs:
        when, tokens = _when(run), tokens_of(run)
        if when is not None and tokens and when.date() in sums and all(run.get(k) == v for k, v in match.items()):
            sums[when.date()] += tokens
    return sorted(sums.items())


# === API 2: Ask AI with any installed agent or a model server ==================================
#
# A port of Maprisma's helper catalog (maprisma_core_kit helpers_shipped.g.dart / helpers_catalog.dart)
# and of Maprisma Chords' ask_ai.dart: one-shot asks without tools, sign-in recognised per helper,
# direct local servers, the port owner check and the unloading of models an ask loaded itself.

ARGV_PROMPT_MAX = 128 * 1024 - 1     # kept for compatibility (API 2); ask() always sends prompts on stdin
MAX_PROMPT = 1024 * 1024             # the longest prompt ask() sends at all (stdin or HTTP)
MAX_LOCAL_REPLY = 2 * MAX_ANSWER     # one HTTP reply of a local server, headers included
CONNECT_TIMEOUT = 0.5                # loopback connect
PROBE_TIMEOUT = 1.5                  # one probe of a local server (its model list), all of it
START_WAIT = 60.0                    # how long a local server ask() started may take to listen
# The one address every local model server is reached at: discovery, the destination shown, every
# request and the consent given for a helper all mean this endpoint (no IPv6 fallback: a separate
# listener on [::1] with the same port would be a different recipient than the one shown).
LOCAL_HOST = "127.0.0.1"
LOCAL_HOSTS = (LOCAL_HOST,)          # the old name: one address since the endpoint fix
# The local servers ask() talks to itself, by id prefix ("llama:<model>" …): their only ports.
LOCAL_PORTS = {"llama": 8080, "ollama": 11434, "lmstudio": 1234}
LOCAL_NAMES = {"llama": "llama-server", "ollama": "Ollama", "lmstudio": "LM Studio"}
LOCAL_TITLES = {"llama": "llama-server", "ollama": "Ollama", "lmstudio": "LM Studio"}
LOCAL_UNITS = {"llama": "llama-server.service", "ollama": "ollama.service"}    # systemd --user
LOCAL_COMMANDS = {"llama": "llama-server", "ollama": "ollama", "lmstudio": "lms"}
# The first tier of the optional "model servers first" order (is_first_tier(), alias is_local()).
# An ordering fact only, never a promise: a loopback listener that answers like llama-server or
# LM Studio may itself pass the question on (a proxy to a cloud model), and Ollama forwards its
# cloud models ("…-cloud", or one made FROM one) to ollama.com. No check here can tell.
FIRST_TIER_KINDS = ("llama", "lmstudio")
LOCAL_SERVER_KINDS = FIRST_TIER_KINDS          # the old name (API 2): the same tier, no promise
# Shown, always, before every send (forwarding_warning(); {helper}: the helper's name, {app}: the
# plugin's). It is true of every helper, a model server on a loopback port included.
FORWARDING_WARNING = ("{helper} may pass your question on to other services (for example a cloud model); "
                      "{app} cannot check this.")
# The old Ollama note (API 2 name): now the same warning, for Ollama.
OLLAMA_NOTE = FORWARDING_WARNING.replace("{helper}", "Ollama")
PROC_NET = ("/proc/net/tcp", "/proc/net/tcp6")
UNIT_DIRS = ("/etc/systemd/user", "/usr/lib/systemd/user")   # besides ~/.config/systemd/user
SYSTEM_UID_MAX = 999
MAX_LOCAL_MODELS = 40
MAX_SOCKETS = 200000
AGENT_FILE_MAX = 256 * 1024 * 1024   # prlimit --fsize for an agent (it has no tools, but still)

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,160}$")
_NOT_CHAT = re.compile(r"tts|whisper|embed|rerank|tokenizer|mmproj|clip|vae|diffusion|flux|sdxl|"
                       r"stable-?diffusion|speech|asr|vision-encoder", re.IGNORECASE)
_REMOTE_TAG = re.compile(r"[:-]cloud$", re.IGNORECASE)   # Ollama's cloud models ("gpt-oss:120b-cloud")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_THINK = re.compile(r"^\s*<think>.*?</think>\s*", re.DOTALL)

# Codex features switched off for an ask (shell, browser, apps … : it only reads the question).
CODEX_OFF = ("shell_tool", "unified_exec", "shell_snapshot", "code_mode_host", "view_image", "image_generation",
             "browser_use", "computer_use", "multi_agent", "sleep_tool", "goals", "tool_suggest", "apps",
             "plugins", "hooks")

# The variables every helper gets (besides HOME): nothing of the session it was started from.
PASSED_ENV = ("PATH", "LANG", "LANGUAGE", "LC_ALL", "LC_MESSAGES", "LC_CTYPE", "TERM", "USER", "LOGNAME", "TZ",
              "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "no_proxy",
              "all_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
              "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "MISE_DATA_DIR")


class AskError(RuntimeError):
    """Why ask() gave no answer: a short text for the user."""


@dataclass(frozen=True)
class HelperFacts:
    name: str
    argv: tuple                  # the one-shot ask without tools (never carries prompt text; prompt goes on stdin)
    stdin: bool = True           # always True: prompt content goes on stdin, never in argv (process list)
    stdin_format: str = "text"   # how the prompt is written there (STDIN_FORMATS): plain text, or agy's NDJSON
    output: str = "text"         # how the answer (and its tokens) come back (OUTPUTS)
    files: tuple = ()            # sign-in files below HOME: one there = signed in
    account: tuple = ()          # (variable, file): the sign-in file below the account folder it names
    keys: tuple = ()             # its provider's API key variables: one set = signed in; no other key reaches it
    passed: tuple = ()           # other variables it needs (its account folder, the session bus for a keyring)
    login: str = ""              # how the user signs in
    note: str = ""
    web: tuple = ()              # ((argv part, replacement), …) for web search/fetch (web=True)
    schema: tuple = ()           # argv for a JSON schema file "{schema}", put before a final "-"
    signed_in: bool = False      # installed counts as signed in (its sign-in is not visible from here)
    verified: bool = False       # its one-shot mode was tried with Ask AI
    sealed: bool = False         # its argv leaves it no tool at all: no file reads, shell, web, MCP servers or
                                 # connectors (each flag as its --help documents it); only a sealed agent
                                 # takes text from third parties (ask(external=True), API 5)


_KEYRING = ("DBUS_SESSION_BUS_ADDRESS",)

# The helpers with a one-shot ask, in the Maprisma catalog's order (gemini, opencode and goose have
# none there: they are left out). Claude Code, Codex, Hermes and pi have their own strict argv.
HELPERS = {
    "claude": HelperFacts(
        "Claude Code",
        ("claude", "-p", "--tools", "", "--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands",
         "--output-format", "json", "--settings", '{"disableAllHooks": true}'),
        stdin=True, output="claude-json", files=(".claude/.credentials.json",),
        account=(("CLAUDE_CONFIG_DIR", ".credentials.json"),), keys=("ANTHROPIC_API_KEY",),
        passed=("CLAUDE_CONFIG_DIR", "OMARCHY_AGENT_CLAUDE_HOME"), login="claude auth login",
        note="No tools: it only reads the question.",
        web=((("--tools", ""), ("--tools", "WebSearch,WebFetch", "--allowedTools", "WebSearch,WebFetch")),),
        verified=True, sealed=True),     # --tools "": no built-in tool; --strict-mcp-config without --mcp-config: no MCP
    "codex": HelperFacts(
        # Not sealed: its read-only sandbox lets it read files, and its --help does not show that no
        # tool other than the shell can read them.
        "Codex",
        ("codex", "exec", "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
         "--ignore-rules", "-c", 'web_search="disabled"', *[a for f in CODEX_OFF for a in ("--disable", f)],
         "--json", "-"),
        stdin=True, output="codex-jsonl", files=(".codex/auth.json",), account=(("CODEX_HOME", "auth.json"),),
        keys=("OPENAI_API_KEY", "CODEX_API_KEY"), passed=("CODEX_HOME", "OMARCHY_AGENT_CODEX_HOME"),
        login="codex login", note="Read-only sandbox without shell, web, MCP or your Codex settings.",
        web=((("exec",), ("--search", "exec")), (("-c", 'web_search="disabled"'), ())),
        schema=("--output-schema", "{schema}"), verified=True),
    "agy": HelperFacts(
        # agy's -p needs the prompt as its argument; it reads stdin only as stream-json (one NDJSON
        # user message, then EOF; checked with agy 1.5.22), and answers with a "result" event.
        "Antigravity CLI",
        ("agy", "--input-format", "stream-json", "--output-format", "stream-json", "--mode=plan", "--sandbox"),
        stdin=True, stdin_format="agy-stream-json", output="agy-stream-json", keys=("GEMINI_API_KEY", "GOOGLE_API_KEY"), passed=_KEYRING, login="agy", signed_in=True,
        note="Plan mode in its sandbox."),
    "cursor-agent": HelperFacts(
        "Cursor CLI",
        ("cursor-agent", "-p", "--mode", "ask", "--sandbox", "enabled", "--output-format", "text"),
        stdin=True, keys=("CURSOR_API_KEY",), passed=_KEYRING, login="cursor-agent login", signed_in=True,
        note="Ask mode in its sandbox."),
    "copilot": HelperFacts(
        # Not sealed: the MCP servers of the user's own Copilot settings (~/.copilot/mcp-config.json,
        # plugins) can only be switched off by name (--disable-mcp-server <name>), not all at once.
        "GitHub Copilot",
        ("copilot", "-s", "--no-ask-user", "--deny-tool=shell", "--deny-tool=write", "--deny-tool=read",
         "--deny-tool=url", "--deny-tool=memory", "--disable-builtin-mcps"),
        stdin=True, keys=("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"), passed=_KEYRING, login="copilot",
        signed_in=True, note="Shell, file reads and writes, web, memory and its GitHub MCP server denied."),
    "grok": HelperFacts(
        "Grok",
        ("grok", "--no-auto-update", "-p", "--output-format", "plain", "--permission-mode", "dontAsk",
         "--sandbox", "read-only"),
        stdin=True, keys=("XAI_API_KEY", "GROK_API_KEY"), passed=("GROK_HOME", "OMARCHY_AGENT_GROK_HOME"), login="grok",
        signed_in=True, note="Read-only sandbox."),
    "hermes": HelperFacts(
        "Hermes", ("hermes", "chat", "--query-file", "-", "--oneshot", "-t", "todo", "--ignore-rules"),
        stdin=True, files=(".hermes/auth.json",), keys=("OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"),
        login="hermes", note="In-memory task list only: no files, terminal, web or MCP.", verified=True,
        sealed=True),     # -t todo: only that toolset (MCP servers are toolsets too, left out)
    "omp": HelperFacts(
        "Oh My Pi", ("omp", "-p", "--no-tools", "--no-extensions"),
        stdin=True, keys=("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"), login="omp",
        signed_in=True, note="No tools or extensions.",
        sealed=True),     # --no-tools: "load no MCP, LSP, extensions, custom tools or memory"
    "openclaw": HelperFacts(
        "OpenClaw",
        ("openclaw", "agent", "exec", "--config-override", '{"tools":{"deny":["*"]}}', "--message-file", "-"),
        stdin=True, keys=("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY"), login="openclaw", signed_in=True,
        note="Every tool denied."),
    "pi": HelperFacts(
        "pi", ("pi", "-p", "--no-session", "--no-tools", "--no-mcp", "--no-extensions", "--no-context-files",
               "--no-approve"),
        stdin=True, files=(".pi/agent/auth.json",), keys=("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"),
        login="pi", note="No tools, MCP servers, extensions or project files.", verified=True,
        sealed=True),
}


@dataclass(frozen=True)
class Helper:
    """One helper Ask AI can use (helpers())."""
    id: str                  # "claude", "pi", "llama:<model>", "lmstudio:<model>", "ollama:<model>" …
    name: str
    kind: str                # "agent" | "local" (llama-server, LM Studio) | "ollama": the id's kind, no promise
    tokens: str              # "plan": tokens or plan limits somewhere; "free": llama-server / LM Studio (no
                             # API tokens of an online service are counted for them; a cost fact only)
    ready: bool              # can answer now (signed in, or a server model that is listed)
    note: str = ""           # what it may do, or why it is not ready
    web: bool = False        # ask(web=True) gives it web search/fetch
    login: str = ""          # how to sign in (agents)
    verified: bool = True    # its one-shot mode was tried with Ask AI
    local: bool = False      # is_first_tier(id): llama-server / LM Studio (an ordering tier, no promise)
    sealed: bool = False     # no tools at all (a server model, or HelperFacts.sealed): may take third-party
                             # text (ask(external=True), API 5)

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class LocalModel:
    provider: str            # the server kind ("llama", "ollama", "lmstudio")
    model: str
    host: str
    port: int


# --- finding helpers -----------------------------------------------------------------------------

def _home_env(home, env) -> tuple[str, dict]:
    env = dict(os.environ if env is None else env)
    return str(home or env.get("HOME") or Path.home()), env


def _is_program(path) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _mise_shims(home: str, env: dict) -> str:
    data = env.get("MISE_DATA_DIR") or ""
    if data.startswith("/"):
        return os.path.join(data, "shims")
    xdg = env.get("XDG_DATA_HOME") or ""
    return os.path.join(xdg if xdg.startswith("/") else os.path.join(home, ".local/share"), "mise", "shims")


def find_command(command: str, *, home=None, env=None) -> str | None:
    """The program for `command`: on PATH, in ~/.local/bin, in ~/.npm-global/bin, or the one mise's
    shim stands for (`mise which`; only when the shim is there: nothing is ever installed)."""
    home, env = _home_env(home, env)
    if not re.match(r"^[A-Za-z0-9_+][A-Za-z0-9._+-]{0,63}$", command or ""):
        return None
    found = shutil.which(command, path=env.get("PATH") or os.defpath)
    if found:
        return found
    for folder in (".local/bin", ".npm-global/bin"):
        candidate = os.path.join(home, folder, command)
        if _is_program(candidate):
            return candidate
    if command == "mise":
        return None
    if not os.path.lexists(os.path.join(_mise_shims(home, env), command)):
        return None
    mise = find_command("mise", home=home, env=env)
    if mise is None:
        return None
    try:
        out, ok = run_bounded([mise, "which", command], max_bytes=4096, timeout=5, env=_helper_env(None, env, home))
    except (OSError, subprocess.SubprocessError):
        return None
    line = out.decode("utf-8", "replace").strip().splitlines()[0] if ok and out.strip() else ""
    return line if line.startswith("/") and _is_program(line) else None


def _read_own(path, max_bytes: int = 1024 * 1024) -> bytes | None:
    """A regular file of this account's own (never through a link), at most max_bytes."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > max_bytes:
            return None
        data = os.read(fd, max_bytes + 1)
        return None if len(data) > max_bytes else data
    except OSError:
        return None
    finally:
        os.close(fd)


def pi_model(home=None) -> str | None:
    """pi's default model name (for the helper's label only) from ~/.pi/agent/settings.json.
    pi is an agent: whatever endpoint it uses, it is never a model-server tier (is_first_tier())."""
    data = _read_own(os.path.join(str(home or Path.home()), ".pi/agent/settings.json"))
    try:
        raw = json.loads(data.decode("utf-8", "replace")) if data is not None else None
    except (ValueError, RecursionError):
        raw = None
    model = raw.get("defaultModel") if isinstance(raw, dict) else None
    return model if isinstance(model, str) and _NAME.match(model) else None


def hermes_model(home=None) -> str | None:
    """Hermes' default model name (model.default, for the helper's label only) from
    ~/.hermes/config.yaml. Hermes is an agent: it is never a model-server tier (is_first_tier())."""
    data = _read_own(os.path.join(str(home or Path.home()), ".hermes/config.yaml"))
    if data is None:
        return None
    model = None
    path = []
    for raw in data.decode("utf-8", "replace").split("\n"):
        line = raw.replace("\t", "        ")
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.match(r"""^(\s*)["']?([A-Za-z0-9_.-]+)["']?:\s*(.*?)\s*$""", line)
        if not match:
            continue
        indent, key, value = len(match[1]), match[2], match[3]
        if value and value[0] in "\"'":
            close = value.find(value[0], 1)
            value = value[1:close] if close > 0 else value[1:]
        elif " #" in value:
            value = value[:value.index(" #")].rstrip()
        while path and path[-1][0] >= indent:
            path.pop()
        parents = [k for _, k in path]
        if parents == ["model"] and key == "default":
            model = value
        path.append((indent, key))
    return model if model and _NAME.match(model) else None


def _signed_in(facts: HelperFacts, home: str, env: dict) -> bool:
    if facts.signed_in or any(env.get(k) for k in facts.keys):
        return True
    places = [os.path.join(home, f) for f in facts.files]
    places += [os.path.join(env[var], name) for var, name in facts.account if (env.get(var) or "").startswith("/")]
    return any(os.path.lexists(p) for p in places)


# --- who listens on a local port -----------------------------------------------------------------

def listeners(port: int, files=None) -> list[int] | None:
    """The owners (uids) of the TCP sockets listening on `port` (IPv4 and IPv6, any address), from
    /proc/net/tcp(6) (the kernel's socket owner, as netlink sock_diag reports it). None: unreadable."""
    found = []
    for n, name in enumerate(PROC_NET if files is None else files):
        try:
            with open(name, encoding="ascii", errors="replace") as handle:
                next(handle, None)
                for count, line in enumerate(handle):
                    if count > MAX_SOCKETS:
                        return None
                    parts = line.split()
                    if len(parts) < 8 or parts[3] != "0A":      # 0A: LISTEN
                        continue
                    if int(parts[1].rsplit(":", 1)[1], 16) == port:
                        found.append(int(parts[7]))
        except FileNotFoundError:
            if n == 0:
                return None          # no /proc/net/tcp: cannot tell (tcp6 is missing without IPv6)
        except (OSError, ValueError, IndexError):
            return None
    return found


def port_is_trusted(port: int, *, files=None, uid: int | None = None, own_only: bool = False) -> bool | None:
    """True: every socket listening on `port` belongs to this user or a system service (uid ≤ 999);
    own_only: to this user only. None: nothing listens there; False: someone else's, or it cannot be told."""
    found = listeners(port, files)
    if found is None:
        return False
    if not found:
        return None
    mine = os.getuid() if uid is None else uid
    return all(owner == mine or (not own_only and owner <= SYSTEM_UID_MAX) for owner in found)


# The server side of one loopback connection in /proc/net/tcp(6): ESTABLISHED (01, an accepted socket
# carries its listener's owner, copied by the kernel when it accepted the connection) or SYN_RECV (03,
# printed with the listener's owner). Other states (TIME_WAIT prints uid 0) never count.
ACCEPTED_STATES = ("01", "03")
PEER_TRIES = 25                      # 25 × 20 ms for the kernel to list the accepted side (it is at once)


def _proc_ip(text: str):
    """An address of /proc/net/tcp(6) (hex, 32-bit words in host byte order); an IPv4-mapped IPv6
    address (a dual-stack listener) as its IPv4 address."""
    raw = bytes.fromhex(text)
    if len(raw) not in (4, 16):
        raise ValueError("not an address")
    if sys.byteorder == "little":
        raw = b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))
    ip = ipaddress.ip_address(raw)
    return ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped is not None else ip


def accepting_owners(port: int, peer, files=None) -> list[int] | None:
    """The owners (uids) of the sockets that accepted the loopback connection from `peer` (our socket's
    (address, port), getsockname()) to 127.0.0.1:`port`: the server side of exactly that connection,
    so the owner of whichever listener took it, not of one seen before. [] : not listed (yet);
    None: unreadable."""
    try:
        host, want_ip, want_port = ipaddress.ip_address(LOCAL_HOST), ipaddress.ip_address(peer[0]), int(peer[1])
    except (ValueError, TypeError, IndexError):
        return None
    found = []
    for n, name in enumerate(PROC_NET if files is None else files):
        try:
            with open(name, encoding="ascii", errors="replace") as handle:
                next(handle, None)
                for count, line in enumerate(handle):
                    if count > MAX_SOCKETS:
                        return None
                    parts = line.split()
                    if len(parts) < 8 or parts[3] not in ACCEPTED_STATES:
                        continue
                    local, remote = parts[1].rsplit(":", 1), parts[2].rsplit(":", 1)
                    if int(local[1], 16) != port or int(remote[1], 16) != want_port:
                        continue
                    if _proc_ip(local[0]) == host and _proc_ip(remote[0]) == want_ip:
                        found.append(int(parts[7]))
        except FileNotFoundError:
            if n == 0:
                return None          # no /proc/net/tcp: cannot tell (tcp6 is missing without IPv6)
        except (OSError, ValueError, IndexError):
            return None
    return found


def check_peer(sock, port: int, *, own_only: bool = False, files=None, uid: int | None = None,
               sleep=time.sleep) -> None:
    """On a connected socket, before any byte is sent: the socket that accepted this very connection
    belongs to this user or a system service (uid ≤ 999); own_only: to this user only (no system
    service either). AskError otherwise, also when it cannot be told. Binds the check to the listener that answers,
    not to one that listened on the port before (a replacement listener is checked itself)."""
    try:
        peer = sock.getsockname()
    except OSError as error:
        raise AskError(f"cannot tell who answers at {LOCAL_HOST}:{port}") from error
    owners: list[int] | None = []
    for _ in range(PEER_TRIES):
        owners = accepting_owners(port, peer, files)
        if owners is None or owners:
            break
        sleep(0.02)
    if not owners:
        raise AskError(f"cannot tell who answers at {LOCAL_HOST}:{port}")
    mine = os.getuid() if uid is None else uid
    if not all(owner == mine or (not own_only and owner <= SYSTEM_UID_MAX) for owner in owners):
        raise AskError(f"port {port} is not your model server")


# --- loopback HTTP to a model server -------------------------------------------------------------

def _stopper(cancel):
    if cancel is None:
        return lambda: False
    if hasattr(cancel, "is_set"):
        return cancel.is_set
    if callable(cancel):
        return lambda: bool(cancel())
    raise TypeError("cancel: a threading.Event or a callable")


def _unchunk(body: bytes, max_chunks: int = 4096) -> bytes | None:
    out, pos = bytearray(), 0
    for _ in range(max_chunks):
        end = body.find(b"\r\n", pos)
        if end < 0:
            return None
        try:
            size = int(body[pos:end].split(b";")[0].strip(), 16)
        except ValueError:
            return None
        if size == 0:
            return bytes(out)
        start = end + 2
        if size < 0 or len(body) < start + size + 2:
            return None
        out += body[start:start + size]
        pos = start + size + 2
    return None


def _connect(port: int, timeout: float) -> socket.socket:
    """A connection to LOCAL_HOST:port, the endpoint destination() names; nothing else is tried."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect((LOCAL_HOST, port))
        return sock
    except OSError as e:
        sock.close()
        raise AskError(f"the model server at {LOCAL_HOST}:{port} does not answer") from e


def local_http(method: str, port: int, path: str, body=None, *, timeout: float = PROBE_TIMEOUT, cancel=None,
               max_bytes: int = MAX_LOCAL_REPLY, own_only: bool = False) -> tuple[int, object]:
    """(HTTP status, JSON reply or None) of one request to a local model server: only to 127.0.0.1
    (LOCAL_HOST, the address destination() names), only on the ports in LOCAL_PORTS; no proxy (a plain
    socket), bounded in time and size; cancel (an Event or callable) closes the request. Nothing is
    sent before check_peer() found that the socket which accepted this connection belongs to this
    user or a system service (own_only=True: to this user only, for a plugin that sends nothing to a
    server of another account, system services included); port_is_trusted() before
    connecting only spares a connection to a listener that is someone else's anyway."""
    if port not in LOCAL_PORTS.values() or not path.startswith("/"):
        raise AskError("not a model server port")
    if port_is_trusted(port, own_only=own_only) is not True:
        raise AskError(f"port {port} is not your model server")
    stopped = _stopper(cancel)
    data = json.dumps(body).encode() if body is not None else b""
    head = (f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAccept: application/json\r\n"
            f"User-Agent: plugin-ai\r\nConnection: close\r\n"
            + (f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n" if body is not None else "")
            + "\r\n").encode()
    deadline = time.monotonic() + timeout
    sock = _connect(port, min(CONNECT_TIMEOUT, timeout))
    reply = bytearray()
    try:
        check_peer(sock, port, own_only=own_only)     # the listener that accepted it, before the first byte
        sock.settimeout(max(0.1, min(5.0, timeout)))
        if stopped():
            raise AskError("cancelled")
        sock.sendall(head + data)
        sock.settimeout(0.2)
        while True:
            if stopped():
                raise AskError("cancelled")
            if time.monotonic() > deadline:
                raise AskError("no answer in time")
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            reply += chunk
            if len(reply) > max_bytes:
                raise AskError("the answer is too long")
    except OSError as error:
        raise AskError(f"the model server on port {port} failed: {error.strerror or error}") from error
    finally:
        sock.close()
    split = reply.find(b"\r\n\r\n")
    if split < 0:
        raise AskError("no valid reply from the model server")
    lines = reply[:split].decode("latin-1").split("\r\n")
    status = lines[0].split(" ")
    # ASCII digits only ("²".isdigit() is True, int("²") fails); a bad reply is an AskError, never more
    if len(status) < 2 or not status[0].startswith("HTTP/1.") or not re.fullmatch(r"[0-9]{3}", status[1]):
        raise AskError("no valid reply from the model server")
    headers = {k.strip().lower(): v.strip() for k, _, v in (h.partition(":") for h in lines[1:])}
    payload = bytes(reply[split + 4:])
    if "chunked" in headers.get("transfer-encoding", "").lower():
        payload = _unchunk(payload)
        if payload is None:
            raise AskError("no valid reply from the model server")
    elif re.fullmatch(r"[0-9]{1,12}", headers.get("content-length", "")):
        payload = payload[:int(headers["content-length"])]
    try:
        value = json.loads(payload.decode("utf-8", "replace")) if payload.strip() else None
    except (ValueError, RecursionError):
        value = None
    return int(status[1]), value


def _ok(code: int) -> bool:
    """A 2xx status (local_http() takes any 3-digit one; 1xx and 3xx are no answer)."""
    return 200 <= code < 300


# Mirrors maprisma_core_kit's localServerModelLoadable (shared_ai.dart 0.4.3): keep the two the same.
_MODEL_FLAGS = frozenset({"-m", "--model", "-hf", "-hfr", "--hf-repo", "-mu", "--model-url", "-dr", "--docker-repo"})
_ALIAS_FLAGS = frozenset({"-a", "--alias"})      # their value is a name, never a flag
_LIVE_STATES = frozenset({"loaded", "loading", "sleeping"})
_MISSING_STATES = frozenset({"incomplete", "downloading", "download_failed", "failed"})


def _model_value(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not value.strip().startswith("-")


def _shortcut_flag(arg: str) -> bool:
    """A built-in model shortcut (--gpt-oss-20b-default, --fim-qwen-7b-spec, …); not --spec-default."""
    if not arg.startswith("--") or arg == "--spec-default":
        return False
    stem = arg[2:]
    if stem.endswith("-default"):
        return len(stem) > len("-default")
    return stem.startswith("fim-") and stem.endswith("-spec")


def _names_model(args: list) -> bool:
    i = 0
    while i < len(args):
        arg = args[i]
        if isinstance(arg, str):
            if arg in _ALIAS_FLAGS:
                i += 2
                continue
            if _shortcut_flag(arg):
                return True
            if arg in _MODEL_FLAGS:
                if i + 1 < len(args) and _model_value(args[i + 1]):
                    return True
            else:
                flag, eq, value = arg.partition("=")
                if eq and flag and flag in _MODEL_FLAGS and _model_value(value):
                    return True
        i += 1
    return False


def local_server_model_loadable(row) -> bool:
    """Whether one row of a model server's /v1/models (or llama.cpp /models) list can be loaded.
    llama-server's router lists every [section] of its models.ini even when no GGUF file is there
    (source "preset", no model in status.args): such a row is no model. True without a status dict
    (single-model llama-server, LM Studio, Ollama); by status.value: loaded/loading/sleeping yes,
    incomplete/downloading/download_failed/failed no; otherwise when status.args names a model
    (-m/--model, -hf/-hfr/--hf-repo, -mu/--model-url, -dr/--docker-repo with a value, also as
    --flag=value, or a built-in --…-default shortcut) or source is a string other than "preset"."""
    if not isinstance(row, dict):
        return False
    status = row.get("status")
    if not isinstance(status, dict):
        return True
    value = status.get("value")
    if isinstance(value, str) and value in _LIVE_STATES:       # a list or dict value is no state
        return True
    if isinstance(value, str) and value in _MISSING_STATES:
        return False
    args = status.get("args")
    if isinstance(args, list) and _names_model(args):
        return True
    source = row.get("source")
    return isinstance(source, str) and source != "" and source != "preset"


def llama_models_folder(home=None, env=None) -> str:
    """llama-server's model folder (LLAMA_ARG_MODELS_DIR in ~/.config/llama.cpp/server.env), "" when
    none is set there; only for the text that says it is empty."""
    home, env = _home_env(home, env)
    config = env.get("XDG_CONFIG_HOME") or ""
    base = config if config.startswith("/") else os.path.join(home, ".config")
    data = _read_own(os.path.join(base, "llama.cpp/server.env"), 64 * 1024)
    found = re.search(rb"^\s*LLAMA_ARG_MODELS_DIR=(.*)$", data or b"", re.MULTILINE)
    value = found.group(1).decode("utf-8", "replace").strip().strip("'\"") if found else ""
    return value if value and len(value) < 4096 and not _ANSI.search(value) and value.isprintable() else ""


def _server_models(kind: str, port: int, cancel=None) -> list[str]:
    """The chat models a running model server offers (its model list). Ollama's cloud models
    (remote_host/remote_model, a "cloud" tag) are left out: a best-effort filter only, never the
    basis of any promise (see FORWARDING_WARNING). llama-server's models.ini sections without a
    model file are left out too (local_server_model_loadable)."""
    code, data = local_http("GET", port, "/api/tags" if kind == "ollama" else "/v1/models", cancel=cancel)
    if not _ok(code) or not isinstance(data, dict):
        return []
    items = data.get("models") if kind == "ollama" else data.get("data")
    out = []
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("model") or "") if kind == "ollama" else str(item.get("id") or "")
        name = name.strip()
        if kind == "ollama" and (item.get("remote_host") or item.get("remote_model") or _REMOTE_TAG.search(name)):
            continue
        if kind != "ollama" and not local_server_model_loadable(item):
            continue
        if _NAME.match(name) and not _NOT_CHAT.search(name) and name not in out:
            out.append(name)
    return out[:MAX_LOCAL_MODELS]


def _kind_of_port(port: int) -> str | None:
    return next((k for k, p in LOCAL_PORTS.items() if p == port), None)


def _local_installed(kind: str, home: str, env: dict) -> bool:
    if find_command(LOCAL_COMMANDS[kind], home=home, env=env) or (
            kind == "lmstudio" and _is_program(os.path.join(home, ".lmstudio/bin/lms"))):
        return True
    unit = LOCAL_UNITS.get(kind)
    return bool(unit) and _unit_file(unit, home, env)


def _unit_file(unit: str, home: str, env: dict) -> bool:
    config = env.get("XDG_CONFIG_HOME") or ""
    folders = [os.path.join(config if config.startswith("/") else os.path.join(home, ".config"), "systemd/user"),
               *UNIT_DIRS]
    return any(os.path.exists(os.path.join(f, unit)) for f in folders)


# --- every installed helper ---------------------------------------------------------------------

def helpers(*, home=None, env=None, probe_local=True, app: str = "") -> list[Helper]:
    """Every installed helper in a stable order: the agents in the catalog's order, then the models
    of the loopback servers (llama-server, Ollama, LM Studio). probe_local: also ask the local
    servers on loopback which models they have (short timeouts; nothing else is contacted).
    A server that is installed but not running is listed as "<kind>:" with ready=False.
    llama-server and LM Studio models are kind "local", tokens "free", local=True (the first tier of
    the optional order: no promise where a question goes). Ollama's are kind "ollama", tokens "plan",
    local=False. A server model's note names the server and its address; app: the plugin's name in
    the forwarding warning a server model's note ends with.
    pi and Hermes are agents like any other (their default model only names them)."""
    home, env = _home_env(home, env)
    found = {c: find_command(c, home=home, env=env) for c in {f.argv[0] for f in HELPERS.values()}}
    labels = {"pi": pi_model(home) if found.get("pi") else None,
              "hermes": hermes_model(home) if found.get("hermes") else None}

    out = []
    for hid, facts in HELPERS.items():
        if not found.get(facts.argv[0]):
            continue
        name = f"{facts.name} · {labels[hid]}" if labels.get(hid) else facts.name
        signed = _signed_in(facts, home, env)
        ready, note = signed, facts.note
        if not signed:
            note = f"Not signed in: run `{facts.login}` in a terminal." if facts.login else "Not signed in."
        if not facts.verified and ready:
            note = f"{note} Not tried with Ask AI yet."
        out.append(Helper(hid, name, "agent", "plan", ready, note.strip(), bool(facts.web), facts.login,
                          facts.verified, sealed=facts.sealed))
    if probe_local:
        seen = set()
        for kind, port in LOCAL_PORTS.items():
            trusted, name = port_is_trusted(port), LOCAL_NAMES[kind]
            local = kind in LOCAL_SERVER_KINDS
            entry_kind, tokens = ("local", "free") if local else ("ollama", "plan")
            if trusted is True:
                try:
                    models = _server_models(kind, port)
                except (AskError, ValueError, RecursionError):
                    models = []
                where = f"127.0.0.1:{port}"
                for model in models:
                    if (port, model) in seen:
                        continue
                    seen.add((port, model))
                    note = f"{name} at {where}. " + FORWARDING_WARNING.format(helper=name, app=app or "this plugin")
                    out.append(Helper(f"{kind}:{model}", f"{LOCAL_TITLES[kind]} · {model}", entry_kind, tokens, True,
                                      note, local=local, sealed=True))
                if not models:
                    folder = llama_models_folder(home, env) if kind == "llama" else ""
                    note = (f"llama.cpp is running — no models in {folder or 'its model folder'} yet."
                            if kind == "llama" else f"{name} is running without a chat model.")
                    out.append(Helper(f"{kind}:", name, entry_kind, tokens, False, note, local=local))
            elif trusted is False:
                out.append(Helper(f"{kind}:", name, entry_kind, tokens, False,
                                  f"Port {port} belongs to another user's program: not used.", local=local))
            elif _local_installed(kind, home, env):
                out.append(Helper(f"{kind}:", name, entry_kind, tokens, False, f"{name} is installed but not running.",
                                  local=local))
    return out


def _helper_field(item, name: str, default=None):
    return item.get(name, default) if isinstance(item, dict) else getattr(item, name, default)


def helper_ready(item) -> bool:
    """Whether a Helper (or a helpers() dict: "ready", else "signed_in") can answer now."""
    if isinstance(item, dict):
        return item.get("ready", item.get("signed_in")) is True
    return getattr(item, "ready", False) is True


def choose_helper(preferred: str = "", *, home=None, env=None, probe_local=True, found=None) -> str | None:
    """The preferred helper when it is ready, None when it is not (never another helper instead);
    with no preference the first ready agent, else the first ready server model, in helpers()' order
    (found: a helpers() list already made). A plugin that wants model servers first uses
    automatic_helper() instead; one with its own order keeps it."""
    found = helpers(home=home, env=env, probe_local=probe_local) if found is None else found
    ready = [h for h in found if helper_ready(h)]
    preferred = (preferred or "").strip()
    if preferred:
        return preferred if any(_helper_field(h, "id") == preferred for h in ready) else None
    agent = next((_helper_field(h, "id") for h in ready if helper_tier(_helper_field(h, "id")) == 2), None)
    return agent or (_helper_field(ready[0], "id") if ready else None)


def _local_id(helper_id: str) -> tuple[str | None, str]:
    kind, sep, model = helper_id.partition(":")
    return (kind, model) if sep and kind in LOCAL_PORTS else (None, "")


def is_first_tier(helper_id: str, *, home=None) -> bool:
    """Whether the id is a llama-server or LM Studio model: tier 0 of the optional "model servers
    first" order. An ordering fact by the id alone, NEVER a promise where a question goes (a
    loopback listener may pass it on, see FORWARDING_WARNING): no text and no consent may depend on
    it. home: unused (API 2 signature)."""
    return isinstance(helper_id, str) and _local_id(helper_id)[0] in FIRST_TIER_KINDS


is_local = is_first_tier      # the old name (API 2): the same tier test, no promise


def helper_tier(helper_id) -> int:
    """The tier of the optional "model servers first" order, by the id alone: 0 llama-server /
    LM Studio, 1 Ollama, 2 an AI agent (anything else)."""
    kind = _local_id(helper_id)[0] if isinstance(helper_id, str) else None
    return 0 if kind in FIRST_TIER_KINDS else 1 if kind == "ollama" else 2


def _helper_name(helper) -> str:
    hid = _helper_field(helper, "id") if not isinstance(helper, str) else helper
    hid = hid if isinstance(hid, str) else ""
    kind, model = _local_id(hid)
    if kind:
        return f"{LOCAL_NAMES[kind]} · {model}" if model else LOCAL_NAMES[kind]
    name = None if isinstance(helper, str) else _helper_field(helper, "name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    facts = HELPERS.get(hid)
    return facts.name if facts else (hid or "this helper")


def destination(helper, *, address: bool = True, at: str = "{name} at {address}") -> str:
    """Where a send to this helper (an id, a Helper or a helpers() dict) goes, for the user, before
    the send: its name ("Claude Code", "pi · qwen3"), and for a model server the server, the model
    and its loopback address ("llama-server · gemma at 127.0.0.1:8080"). address=False: the name
    only. at: the wording for a server (a plugin's translation), with {name} and {address}."""
    name = _helper_name(helper)
    hid = helper if isinstance(helper, str) else _helper_field(helper, "id")
    kind = _local_id(hid)[0] if isinstance(hid, str) else None
    if not address or not kind:
        return name
    return at.format(name=name, address=f"{LOCAL_HOST}:{LOCAL_PORTS[kind]}")


def forwarding_warning(helper, app: str = "this plugin", *, text: str = FORWARDING_WARNING) -> str:
    """FORWARDING_WARNING for this helper (its name, destination(address=False)) and plugin: shown,
    always, before every send. text: the plugin's translation, with {helper} and {app}."""
    return text.format(helper=destination(helper, address=False), app=app)


def automatic_order(items) -> list:
    """Helpers (Helper objects or dicts with a str "id") in the "model servers first" order: llama-server and
    LM Studio, then Ollama, AI agents last; stable within a tier. Nothing in this module uses it on
    its own: helpers() and choose_helper() keep their order, a plugin opts in."""
    return sorted((h for h in items or () if isinstance(_helper_field(h, "id"), str)),
                  key=lambda h: helper_tier(_helper_field(h, "id")))


def automatic_helper(items):
    """The first ready helper in automatic_order(items), None when none is ready (no other fallback)."""
    return next((h for h in automatic_order(items) if helper_ready(h)), None)


# --- server models an ask loaded itself ----------------------------------------------------------

_OWNED: dict = {}            # "port|model" -> (kind, port, model): loaded by an ask, not before it
_OWNED_LOCK = threading.Lock()


def _loaded(kind: str, port: int, model: str) -> bool | None:
    """Whether the server has `model` in memory (llama-server's router, Ollama); None: cannot tell."""
    try:
        if kind == "llama":
            code, data = local_http("GET", port, "/models")
            entries = data.get("data") if isinstance(data, dict) and _ok(code) else None
            if not isinstance(entries, list) or not any(isinstance(e, dict) and "status" in e for e in entries):
                return None
            entry = next((e for e in entries if isinstance(e, dict) and e.get("id") == model), None)
            status = entry.get("status") if entry else None
            value = status.get("value") if isinstance(status, dict) else status
            return value in ("loaded", "loading", "sleeping") if isinstance(value, str) else None
        if kind == "ollama":
            code, data = local_http("GET", port, "/api/ps")
            if not _ok(code) or not isinstance(data, dict) or not isinstance(data.get("models"), list):
                return None
            names = {str(e.get("name") or e.get("model") or "") for e in data["models"] if isinstance(e, dict)}
            return model in names or f"{model}:latest" in names
    except AskError:
        return None
    return None


def _service_env(env: dict) -> dict:
    return {k: env[k] for k in ("PATH", "HOME", "LANG", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS") if env.get(k)}


def _start_server(kind: str, port: int, env: dict, stopped) -> None:
    unit = LOCAL_UNITS.get(kind)
    systemctl = shutil.which("systemctl", path=env.get("PATH") or os.defpath)
    home = env.get("HOME") or str(Path.home())
    # only a user unit that exists (as documented); nothing else is ever started
    if not unit or not systemctl or not _unit_file(unit, home, env):
        raise AskError(f"{LOCAL_NAMES.get(kind, 'the model server')} is not running")
    try:
        _out, ok = run_bounded([systemctl, "--user", "start", "--no-block", unit], max_bytes=4096, timeout=10,
                               env=_service_env(env))
    except (OSError, subprocess.SubprocessError):
        ok = False
    if not ok:
        raise AskError(f"could not start {unit}")
    end = time.monotonic() + START_WAIT
    while time.monotonic() < end:
        if stopped():
            raise AskError("cancelled")
        trusted = port_is_trusted(port)
        if trusted:
            return
        if trusted is False:
            raise AskError(f"port {port} is not your model server")
        time.sleep(0.25)
    raise AskError(f"{unit} did not answer")


def _prepare_local(m: LocalModel, env: dict, stopped, start: bool = True) -> bool | None:
    """Make sure the model's server listens (starting its unit if needed; start=False: never, a server
    that is down is an error); whether the model was loaded before (False: this ask loads it)."""
    trusted, kind = port_is_trusted(m.port), _kind_of_port(m.port)
    if trusted is False:
        raise AskError(f"port {m.port} is not your model server")
    if trusted:
        return _loaded(kind, m.port, m.model) if kind else None
    if kind is None or not start:
        raise AskError(f"{LOCAL_NAMES.get(kind) or f'the model server ({m.provider})'} is not running")
    _start_server(kind, m.port, env, stopped)
    return False


def _remember(m: LocalModel, before: bool | None) -> None:
    kind = _kind_of_port(m.port)
    if before is not False or kind not in LOCAL_UNITS:
        return
    if _loaded(kind, m.port, m.model):
        with _OWNED_LOCK:
            _OWNED[f"{m.port}|{m.model}"] = (kind, m.port, m.model)


def owned_local() -> list[str]:
    """The server models ("port|model") that asks loaded and that are still loaded."""
    with _OWNED_LOCK:
        return list(_OWNED)


def release_local(keep: str | None = None) -> list[str]:
    """Unload the server models an ask loaded itself (never one that was loaded before it); keep: a
    "port|model" to leave loaded. The ones unloaded."""
    with _OWNED_LOCK:
        todo = [(k, v) for k, v in _OWNED.items() if k != keep]
    done = []
    for key, (kind, port, model) in todo:
        try:
            if kind == "llama":
                code, _ = local_http("POST", port, "/models/unload", {"model": model}, timeout=10)
            else:
                code, _ = local_http("POST", port, "/api/generate", {"model": model, "prompt": "", "keep_alive": 0},
                                     timeout=10)
        except AskError:
            continue
        if _ok(code):
            with _OWNED_LOCK:
                _OWNED.pop(key, None)
            done.append(key)
    return done


# --- one ask -------------------------------------------------------------------------------------

def _helper_env(facts: HelperFacts | None, env: dict, home: str) -> dict:
    """A minimal environment: the locale, PATH, proxies, the XDG folders, HOME and only this
    helper's own key and account variables (never an agent session's variables)."""
    out = {k: env[k] for k in PASSED_ENV if env.get(k)}
    out["HOME"] = home
    out["NO_COLOR"] = "1"
    for k in (facts.keys + facts.passed) if facts else ():
        if env.get(k):
            out[k] = env[k]
    for k in list(out):
        if k in SESSION_VARS or k.startswith("CLAUDE_CODE_"):
            del out[k]
    return out


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


def _run_helper(argv: list, data: bytes | None, *, env: dict, cwd: str, timeout: float, stopped,
                max_bytes: int = MAX_ANSWER) -> tuple[bytes, bytes, int]:
    """argv (no shell) in its own process group, prompt `data` on stdin (never in process
    arguments); returns (stdout, stderr tail, exit code). Cancel, the deadline or too much output
    kill the whole group (AskError)."""
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd, env=env,
                                start_new_session=True, close_fds=True)
    except OSError as error:
        raise AskError(f"could not start {os.path.basename(argv[0])}: {error.strerror or error}") from error
    out, err, err_total = bytearray(), bytearray(), 0
    pending = memoryview(data) if data else None
    sel = selectors.DefaultSelector()
    try:
        for stream in (proc.stdout, proc.stderr):
            os.set_blocking(stream.fileno(), False)
            sel.register(stream, selectors.EVENT_READ)
        if proc.stdin is not None:
            if pending:
                os.set_blocking(proc.stdin.fileno(), False)
                sel.register(proc.stdin, selectors.EVENT_WRITE)
            else:
                proc.stdin.close()
        deadline, drain_until = time.monotonic() + timeout, None
        while sel.get_map():
            if stopped():
                raise AskError("cancelled")
            now = time.monotonic()
            if now > deadline:
                raise AskError("no answer in time")
            if drain_until is not None and now > drain_until:
                break
            for key, _events in sel.select(0.05):
                stream = key.fileobj
                if stream is proc.stdin:
                    try:
                        pending = pending[os.write(stream.fileno(), pending[:65536]):]
                    except BlockingIOError:
                        continue
                    except OSError:
                        pending = None
                    if not pending:
                        sel.unregister(stream)
                        stream.close()
                    continue
                try:
                    chunk = os.read(stream.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    sel.unregister(stream)
                    continue
                if stream is proc.stdout:
                    if len(out) + len(chunk) > max_bytes:
                        raise AskError("the answer is too long")
                    out += chunk
                else:
                    err_total += len(chunk)
                    if err_total > 2 * max_bytes:
                        raise AskError("the answer is too long")
                    err = (err + chunk)[-4096:]
            if drain_until is None and proc.poll() is not None:
                _kill_group(proc)                    # what it left behind
                drain_until = time.monotonic() + 2
        while proc.poll() is None:                   # its output closed, it still runs
            if stopped():
                raise AskError("cancelled")
            if time.monotonic() > deadline:
                raise AskError("no answer in time")
            time.sleep(0.05)
        return bytes(out), bytes(err), proc.returncode
    finally:
        _kill_group(proc)
        sel.close()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        proc.wait()


def _schema_hint(schema) -> str:
    return ("Answer with one JSON object that matches this JSON schema, and nothing else:\n"
            + json.dumps(schema, separators=(",", ":")))


def _replace(parts: list, old: tuple, new: tuple) -> list:
    for i in range(len(parts) - len(old) + 1):
        if tuple(parts[i:i + len(old)]) == old:
            return parts[:i] + list(new) + parts[i + len(old):]
    return parts


def ask_argv(helper_id: str, program: str, prompt: str, *, web: bool = False,
             schema_file: str | None = None) -> tuple[list[str], bytes]:
    """(argv, stdin) for one ask by a catalog helper: no shell; NULs dropped; prompt content is
    never passed in argv (always sent on stdin so other local users cannot see it in process args)."""
    facts = HELPERS[helper_id]
    if not facts.stdin or any("{prompt}" in a for a in facts.argv):
        raise AskError("helper must read prompt from stdin")
    parts = list(facts.argv[1:])
    if web:
        for old, new in facts.web:
            parts = _replace(parts, old, new)
    if schema_file and facts.schema:
        schema = [schema_file if a == "{schema}" else a for a in facts.schema]
        parts = parts[:-1] + schema + parts[-1:] if parts and parts[-1] == "-" else parts + schema
    if any("{prompt}" in a for a in parts):
        raise AskError("helper must read prompt from stdin")
    return [program] + parts, stdin_bytes(facts.stdin_format, _clean_text(prompt))


def stdin_bytes(fmt: str, prompt: str) -> bytes:
    """The prompt as a helper reads it on stdin: plain text, or agy's one NDJSON user message."""
    if fmt == "agy-stream-json":
        message = {"event": "user", "message": {"role": "user", "content": [{"type": "text", "text": prompt}]}}
        return (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8", "replace")
    if fmt != "text":
        raise AskError("unknown stdin format")
    return prompt.encode("utf-8", "replace")


# ask(approved=…) to a helper id that is not in it: the user did not approve that helper for this data.
NOT_APPROVED_ERROR = "this helper is not approved for this data"
LOCAL_DRIFT_ERROR = NOT_APPROVED_ERROR      # the old name (API 2)
# ask(external=True) to an agent that keeps tools (HelperFacts.sealed is False), or with web=True
TOOLS_ERROR = "this helper keeps tools that cannot be switched off: text from other sources is not sent to it"


def takes_private_data(helper_id) -> bool:
    """Whether private data (saved favorites, nicknames, notes … : ask(approved=…)) may go to this
    helper at all, after the user's consent: an AI agent, yes; a model server, never (API 5). What
    answers on its loopback port cannot be identified beyond its account (a replacement listener, an
    ssh -L or container forward, a proxy to a cloud model), so a consent could only name an address."""
    return isinstance(helper_id, str) and bool(helper_id.strip()) and not _local_id(helper_id)[0]


def is_sealed(helper_id) -> bool:
    """Whether the helper runs without any tool: a server model (a chat request, no tools), or an agent
    whose argv switches off every tool and MCP server (HelperFacts.sealed). Only these take text from
    third parties (ask(external=True))."""
    if not isinstance(helper_id, str):
        return False
    if _local_id(helper_id)[0]:
        return True
    facts = HELPERS.get(helper_id)
    return bool(facts and facts.sealed)


def _ask_agent(helper_id, prompt, schema, timeout, web, stopped, home, env) -> tuple[str, Usage | None]:
    facts = HELPERS.get(helper_id)
    if facts is None:
        raise AskError("unknown helper")
    program = find_command(facts.argv[0], home=home, env=env)
    if program is None:
        raise AskError("not installed")
    text = f"{prompt}\n\n{_schema_hint(schema)}" if schema is not None else prompt
    with tempfile.TemporaryDirectory(prefix="plugin-ai-ask-", ignore_cleanup_errors=True) as work:
        schema_file = None
        if schema is not None and facts.schema:
            schema_file = os.path.join(work, "schema.json")
            with open(schema_file, "w", encoding="utf-8") as handle:
                json.dump(schema, handle)
        argv, data = ask_argv(helper_id, program, text, web=web and bool(facts.web), schema_file=schema_file)
        prlimit = shutil.which("prlimit", path=env.get("PATH") or os.defpath)
        if prlimit:
            argv = [prlimit, f"--fsize={AGENT_FILE_MAX}:{AGENT_FILE_MAX}", "--"] + argv
        child_env = _helper_env(facts, env, home)
        out, err, code = _run_helper(argv, data, env=child_env, cwd=work, timeout=timeout, stopped=stopped)
    if stopped():
        raise AskError("cancelled")
    raw = out.decode("utf-8", "replace")
    tail = _ANSI.sub("", err.decode("utf-8", "replace")).strip()[-400:]
    if code and facts.output == "text":
        # Plain text has no result record to tell an answer from the CLI's own error or usage text
        # (sign-in, rate limit, unknown flag …): a failed exit is a failed ask, never an answer.
        said = tail or " ".join(_ANSI.sub("", raw).split())[-400:]
        raise AskError(f"exit {code}: {said}" if said else f"exit {code}")
    try:
        answer, usage = parse_output(facts.output, raw)
    except RuntimeError as error:                    # the agent's own error (not signed in, limits …)
        raise AskError(str(error)) from error
    except ValueError as error:
        raise AskError(tail or (f"exit {code}" if code else str(error))) from error
    answer = _ANSI.sub("", answer).strip()
    if not answer:      # (structured output: a result record with a non-zero exit still counts)
        raise AskError(tail or (f"exit {code}" if code else "empty answer"))
    return answer, usage


def _schema_name(schema) -> str:
    title = schema.get("title") if isinstance(schema, dict) else None
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", title if isinstance(title, str) else "").strip("_")[:64]
    return name or "answer"


def _server_body(kind, model, messages, schema) -> tuple[str, dict]:
    """(path, body) of one chat request. With a schema: temperature 0 and the server's structured
    output (Ollama `format: <schema>`, llama.cpp / LM Studio `response_format: json_schema`, strict)."""
    temperature = 0 if schema is not None else 0.2
    if kind == "ollama":
        body = {"model": model, "stream": False, "messages": messages, "options": {"temperature": temperature}}
        if schema is not None:
            body["format"] = schema
        return "/api/chat", body
    body = {"model": model, "stream": False, "temperature": temperature, "messages": messages}
    if schema is not None:
        body["response_format"] = {"type": "json_schema",
                                   "json_schema": {"name": _schema_name(schema), "schema": schema, "strict": True}}
    return "/v1/chat/completions", body


def _ask_server(kind, model, prompt, schema, timeout, stopped, env) -> tuple[str, Usage | None]:
    if not _NAME.match(model or ""):
        raise AskError("unknown server model")
    port = LOCAL_PORTS[kind]
    local = LocalModel(kind, model, "127.0.0.1", port)
    messages = ([{"role": "system", "content": _schema_hint(schema)}] if schema is not None else []) + [
        {"role": "user", "content": prompt}]
    path, body = _server_body(kind, model, messages, schema)   # with a schema: structured output
    deadline = time.monotonic() + timeout
    # Never starts ollama.service for an ask: Ollama that is down is an error ("Ollama is not running").
    before = _prepare_local(local, env, stopped, start=kind != "ollama")
    try:
        if kind == "ollama" and not {model, f"{model}:latest"} & set(_server_models(kind, port, cancel=stopped)):
            # best effort only, no promise (FORWARDING_WARNING): a model Ollama lists as a cloud one is not asked
            raise AskError("Ollama does not list this model (its cloud models are not used)")
        if stopped():
            raise AskError("cancelled")
        left = deadline - time.monotonic()
        if left <= 0:
            raise AskError("no answer in time")
        # Exactly one request: any failure (also 503 "still loading", or 400 for a schema the server
        # does not take) is an error, never a second or weaker request.
        code, data = local_http("POST", port, path, body, timeout=left, cancel=stopped)
    finally:
        _remember(local, before)
    if stopped():
        raise AskError("cancelled")
    if code == 503:
        raise AskError(f"{LOCAL_NAMES[kind]} is still loading the model: ask again in a moment")
    if not _ok(code) or not isinstance(data, dict):
        error = data.get("error") if isinstance(data, dict) else None
        message = error.get("message") if isinstance(error, dict) else error
        raise AskError(f"{LOCAL_NAMES[kind]}: {str(message or f'HTTP {code}')[:200]}")
    content, usage = None, None
    if kind == "ollama":
        message = data.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if "prompt_eval_count" in data or "eval_count" in data:
            usage = Usage(_int(data.get("prompt_eval_count")), 0, _int(data.get("eval_count")), cost=0.0)
    else:
        choices = data.get("choices")
        message = choices[0].get("message") if isinstance(choices, list) and choices and isinstance(
            choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        used = data.get("usage")
        if isinstance(used, dict):
            details = used.get("prompt_tokens_details")
            cached = _int(details.get("cached_tokens")) if isinstance(details, dict) else 0
            usage = Usage(max(0, _int(used.get("prompt_tokens")) - cached), cached, _int(used.get("completion_tokens")),
                          cost=0.0)
    if not isinstance(content, str) or not _THINK.sub("", content).strip():
        raise AskError(f"{LOCAL_NAMES[kind]} gave an empty answer")
    return _THINK.sub("", content).strip(), usage


def ask(helper_id: str, prompt: str, *, schema: dict | None = None, plugin: str, task: str,
        timeout: float = TIMEOUT, web: bool = False, cancel=None, result_of=None, home=None,
        env=None, approved=None, external: bool = False) -> str:
    """One answer as text from any helper id of helpers(): an agent through its one-shot argv
    without tools (prompt content is always passed on stdin, never in process arguments; web=True:
    web search/fetch for the agents that can, Helper.web), or a server model through its server's
    chat completion HTTP request body (loopback only; the server may still pass it on). schema: the
    answer should be one JSON object matching it (said in the prompt; Codex also gets it as
    --output-schema; local servers get it as structured output at temperature 0 in their one
    request: a server that refuses it is an error). The run and its tokens go into the shared log
    (server models: cost 0); result_of(answer) -> short text, as in look_up (its error is raised as
    it is). cancel: a threading.Event or a callable; set, the agent's process group is killed or the
    HTTP request closed. approved: for private data, the helper ids the user explicitly approved
    for it (the plugin stores that consent per helper id, names the destination and shows the
    forwarding warning when it asks, and lets the user take it back); a helper id not in it raises
    AskError(NOT_APPROVED_ERROR) before anything runs. None: no such limit (data the user sends
    with a click that names the destination). With approved, a server model is always refused
    (NOT_APPROVED_ERROR, API 5): private data never goes to a model server (takes_private_data()).
    external: the prompt carries text from third parties (web pages, guides, metadata): only a
    helper without tools (is_sealed()) and no web search; anything else raises
    AskError(TOOLS_ERROR) before anything runs (API 5). Raises AskError."""
    if not isinstance(helper_id, str) or not _ID.match(helper_id):
        raise AskError("unknown helper")
    home, env = _home_env(home, env)
    stopped = _stopper(cancel)
    usage, ok, result = None, False, ""
    try:
        if not isinstance(prompt, str) or not prompt.strip():
            raise AskError("empty question")
        prompt = _clean_text(prompt)
        if len(prompt.encode()) > MAX_PROMPT:
            raise AskError("the question is too long")
        if stopped():
            raise AskError("cancelled")
        kind, model = _local_id(helper_id)
        if approved is not None:
            allowed = {approved} if isinstance(approved, str) else set(approved)
            if helper_id not in allowed or not takes_private_data(helper_id):
                raise AskError(NOT_APPROVED_ERROR)
        if external and (web or not is_sealed(helper_id)):
            raise AskError(TOOLS_ERROR)
        try:
            if kind:
                answer, usage = _ask_server(kind, model, prompt, schema, timeout, stopped, env)
            else:
                answer, usage = _ask_agent(helper_id, prompt, schema, timeout, web, stopped, home, env)
        except AskError:
            raise
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            raise AskError(str(error)[:400] or type(error).__name__) from error
        ok = True
        if result_of is not None:
            try:
                result = str(result_of(answer) or "")
            except Exception as error:      # the answer did not hold up: the run counts as failed
                ok, result = False, str(error)[:120]
                raise
        return answer
    except Exception as error:
        result = result or str(error)[:120]
        raise
    finally:
        record(plugin, task, helper_id, usage, ok, result)
