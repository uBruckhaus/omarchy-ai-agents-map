"""Updates for the installed agents and local LLMs, in the hint area below the cards.

Each is checked the way it was installed, so Update installs what was found:
- mise (most agents): `mise outdated --json`, one call for all; Update runs
  `mise upgrade <tool>` in a terminal of its own (MISE_USE_VERSIONS_HOST=0: from
  the tool's own releases, as mise's version service can lag behind).
- Claude Code: also its release channel (`autoUpdatesChannel` in
  ~/.claude/settings.json, "latest" or "stable") from npm's dist-tags, as its own
  "Update available!" message; Update runs `claude update` (its own installer)
  or `mise upgrade claude`.
- installed by AI Agents Map (install_ctl: local LLMs, DeepSeek Harness): the
  installer's latest release; Update opens the Update page (SHA-256 checked there).
- system packages are left to the system's own updates.

Checked in the background on open, at most every CHECK_EVERY seconds (the
answers are cached owner-only). Nothing is installed or run here except
`mise outdated`: an update runs only when the user clicks Update.
"""

import json
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import ai_core
import harnesses
import netfetch

TAGS_URL = "https://registry.npmjs.org/-/package/@anthropic-ai/claude-code/dist-tags"
CACHE = Path.home() / ".cache/ai-agents-map/updates.json"
CLAUDE_SETTINGS = Path.home() / ".claude/settings.json"
CHECK_EVERY = 6 * 3600
CHANNELS = ("latest", "stable")
MAX_OUTPUT = 256 * 1024
_VERSION = re.compile(r"\d{1,6}(\.\d{1,6}){1,3}")
_TOOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}")
_SHOWN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")      # a version as shown (also b6500, 2026.10.16-e3cb207)


@dataclass
class Update:
    kind: str                  # "agent" or "runtime"
    key: str                   # agent command or runtime key
    name: str
    current: str
    available: str
    command: list = field(default_factory=list)   # run in a terminal (mise, claude update)
    page: bool = False         # True: AI Agents Map's own Update page


def parse(version: str) -> tuple | None:
    version = str(version or "").strip().lstrip("v").split("-")[0]
    return tuple(int(p) for p in version.split(".")) if _VERSION.fullmatch(version) else None


def newer(available: str, installed: str) -> bool:
    a, b = parse(available), parse(installed)
    return a is not None and b is not None and a > b


def channel(settings: Path = CLAUDE_SETTINGS) -> str:
    value = ai_core.load_settings(settings).get("autoUpdatesChannel")
    return value if value in CHANNELS else "latest"


# --- the sources --------------------------------------------------------------------------------

def claude_channel_latest(chan: str, fetch=None) -> str | None:
    try:
        tags = (fetch or netfetch.fetch_json)(TAGS_URL, max_bytes=16 * 1024, timeout=10, redirects=0)
    except netfetch.FetchError:
        return None
    version = tags.get(chan) if isinstance(tags, dict) else None
    return version if isinstance(version, str) and parse(version) else None


def mise_outdated(run=None) -> dict:
    """mise tool name -> (current, latest), from `mise outdated --json`."""
    if not shutil.which("mise"):
        return {}
    out, ok = (run or ai_core.read_bounded_output)(["mise", "outdated", "--json"], max_bytes=MAX_OUTPUT, timeout=60)
    if not ok:
        return {}
    try:
        data = json.loads(out.decode("utf-8", "replace") or "{}")
    except ValueError:
        return {}
    found = {}
    for name, item in (data.items() if isinstance(data, dict) else []):
        if not isinstance(item, dict) or not _TOOL.fullmatch(str(name)):
            continue
        current, latest = str(item.get("current") or ""), str(item.get("latest") or "")
        if _SHOWN.fullmatch(current) and _SHOWN.fullmatch(latest) and current != latest:
            found[name] = (current, latest)
    return found


def _safe_mise_tool(tool: str) -> bool:
    """Reject unpinned mise http(s) backend tools (mutable URL without verified digest)."""
    low = str(tool or "").strip().lower()
    return bool(low) and not low.startswith(("http:", "https:")) and "url=" not in low


def mise_command_of(tool: str) -> str:
    """The agent command a mise tool name stands for: "http:muse" -> "muse"."""
    return tool.rsplit(":", 1)[-1].rsplit("/", 1)[-1]


def installer_latest(inst, gpu) -> str | None:
    """The newest release of one of our installs, for the build that is installed."""
    current = inst.current_version()
    build = next((key for key, _label in inst.builds if current.endswith(key)), "")
    try:
        release = inst.latest(gpu, build)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, netfetch.FetchError):
        return None
    version = getattr(release, "version", "")
    return version if _SHOWN.fullmatch(version or "") else None


# --- all of them ------------------------------------------------------------------------------

def check(agent_list, runtimes, now: float | None = None, cache: Path = CACHE, sources=None) -> list[Update]:
    """What can be updated now; the web is asked at most every CHECK_EVERY seconds."""
    import install_ctl
    now = time.time() if now is None else now
    saved = ai_core.load_settings(cache)
    if isinstance(saved.get("checked"), (int, float)) and 0 <= now - saved["checked"] < CHECK_EVERY \
            and isinstance(saved.get("updates"), list):
        found = [Update(**u) for u in saved["updates"] if _usable(u)]
        return still_open(found, agent_list, runtimes)
    sources = sources or {}
    found = []
    installed = {a.command: a for a in agent_list if a.installed}
    # mise
    mise_agents = {a.command for a in installed.values() if a.source == "mise"}
    if mise_agents:
        for tool, (current, latest) in (sources.get("mise") or mise_outdated)().items():
            if not _safe_mise_tool(tool):
                continue
            agent = installed.get(mise_command_of(tool))
            if agent is not None and agent.command in mise_agents:
                found.append(Update("agent", agent.command, agent.name, current, latest,
                                    command=["mise", "upgrade", tool]))
    # Agents with an updater of their own (Claude Code: its own channel, as its "Update available!"
    # message; mise's version list can lag behind it for hours, the mise upgrade then reads GitHub
    # directly, see run_in_terminal). The channel is Claude Code's setting, the only such agent so far.
    for h in harnesses.all_harnesses():
        agent = installed.get(h.command)
        if not h.self_update or h.latest is None or agent is None:
            continue
        command = list(h.self_update) if agent.source == "own" and shutil.which(h.self_update[0]) \
            else ["mise", "upgrade", h.command] if agent.source == "mise" else None
        if command and not any(u.key == h.command for u in found):
            latest = (sources.get(h.command) or h.latest)(channel())
            if latest and newer(latest, agent.version):
                found.append(Update("agent", h.command, agent.name, agent.version, latest, command=command))
    # ours: local LLMs and agents AI Agents Map installed
    ours = [(k, a.name, "agent") for k, a in installed.items() if k in install_ctl.AGENT_INSTALLERS] + \
           [(rt.key, rt.name, "runtime") for rt in runtimes if rt.installed]
    gpu = None
    for key, name, kind in ours:
        inst = install_ctl.installer(key)
        if inst is None or not inst.can_install or inst.installed_folder() is None:
            continue
        if gpu is None:
            gpu = (sources.get("gpu") or install_ctl.detect_gpu)()
        latest = (sources.get("installer") or installer_latest)(inst, gpu)
        current = inst.current_version()
        if latest and current and latest != current and not newer(current, latest):
            found.append(Update(kind, key, name, current, latest, page=True))
    try:
        ai_core.atomic_write(cache, json.dumps({"checked": now, "updates": [asdict(u) for u in found]}))
    except OSError:
        pass
    return found


def self_updates() -> tuple:
    """The agents' own updaters now: built-in adapters', and those of signed add-ons that declare
    the "updater" capability (addon_api checks they are plain words)."""
    import install_recipes
    return tuple(list(h.self_update) for h in harnesses.all_harnesses()
                 if h.self_update and install_recipes._plain(h.self_update) is not None)


def _allowed(argv: list) -> bool:
    """The only commands an update may run: mise's upgrade (non-http), or an agent's own updater."""
    if argv[:2] == ["mise", "upgrade"]:
        return len(argv) == 3 and _safe_mise_tool(argv[2])
    return any(argv[:len(u)] == u for u in self_updates())


def _usable(u) -> bool:
    if not isinstance(u, dict) or set(u) != set(Update.__dataclass_fields__):
        return False
    command = u.get("command")
    return u["kind"] in ("agent", "runtime") and all(isinstance(u[k], str) for k in ("key", "name", "current", "available")) \
        and isinstance(command, list) and (command == [] or _allowed(command))


def still_open(found: list[Update], agent_list, runtimes) -> list[Update]:
    """Cached updates not installed since (the installed version moved on), and only while the
    agent is still installed the way the update's command expects: `mise upgrade` for a mise
    install, its own updater for its own install (never for a system package, e.g. Omarchy 4.6's)."""
    installed = {a.command: a for a in agent_list if a.installed}
    left = []
    for u in found:
        if u.kind == "agent" and u.command:
            agent = installed.get(u.key)
            if agent is None or agent.version != u.current:
                continue
            if agent.source != ("mise" if u.command[:2] == ["mise", "upgrade"] else "own"):
                continue
        if u.kind == "runtime" and not any(rt.key == u.key and rt.installed for rt in runtimes):
            continue
        if u.page:
            import install_ctl
            inst = install_ctl.installer(u.key)
            if inst is None or inst.current_version() != u.current:
                continue
        left.append(u)
    return left


def forget(cache: Path = CACHE):
    """After an update was started: ask again on the next open."""
    try:
        cache.unlink(missing_ok=True)
    except OSError:
        pass


def run_in_terminal(argv: list[str]) -> bool:
    """argv in a terminal window of its own that waits at the end (desktop.run_in_terminal)."""
    if not argv or not _allowed(argv) or not all(_TOOL.fullmatch(a) for a in argv):
        return False
    # mise's version service can lag behind a release; read the versions from the source (still checksummed).
    import desktop
    return desktop.run_in_terminal(argv, {"MISE_USE_VERSIONS_HOST": "0"} if argv[0] == "mise" else None)


def task_prompt(update: Update) -> str:
    """Update with AI… (Maprisma task 068, updates.task): the update as a task for an agent. With an
    update command (mise, the agent's own updater) the agent checks the release first and runs it after
    the user agrees; an update of the app's own installer is only looked into (its Update page downloads
    it and checks its SHA-256)."""
    name, current, available = update.name, update.current, update.available
    if not update.command:
        return (f'"{name}" {available} is out (I have {current}). AI Agents Map installed it with its own '
                "installer, which downloads the release and checks its SHA-256. Look up on the program's "
                f"official release page or changelog what changes from {current} to {available} for me "
                "(breaking changes, new requirements, models or settings that need care) and tell me in a few "
                "lines whether to update now. Do not download, install or change anything: AI Agents Map's "
                "Update page installs it.")
    words = (["env", "MISE_USE_VERSIONS_HOST=0"] if update.command[0] == "mise" else []) + list(update.command)
    return (f'Update "{name}" from {current} to {available}. It was installed so that this command updates '
            f"it: {' '.join(words)}\n"
            f"First check on the program's official release page or changelog that {available} is out, and "
            "show me in a few lines what changes for me (breaking changes, new requirements). If it runs right "
            "now, tell me: the update replaces its program while it works. Then, after I agree, run that "
            "command and show me the version it reports afterwards. Do not change its settings, sign-ins or "
            "any other program. Ask me before each step that changes something.")


def update_helper(key: str, taskers: list) -> str | None:
    """The agent that takes an update task: the first that can (the one for AI checks first), never the
    agent being updated while another can (its program is replaced under its feet)."""
    return next((c for c in taskers if c != key), taskers[0] if taskers else None)
