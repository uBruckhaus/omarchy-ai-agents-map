"""Any other desktop (GNOME, KDE, …): the generic implementation of desktop.py's interface.

- app identity and configuration paths: identity.py, independently of this backend
- theme: libadwaita's colours for the system's light or dark style and accent
  colour (Adw.StyleManager, else `gsettings` org.gnome.desktop.interface
  color-scheme / accent-color; light and blue when unknown); windows have
  libadwaita's 12 px corners
- windows: GTK itself (the window is handed over with attach_window); the
  desktop draws the title bar
- terminals: xdg-terminal-exec, $TERMINAL, then the usual ones (Console, Ptyxis,
  GNOME Terminal, Konsole, COSMIC Terminal, Xfce Terminal, foot, Alacritty, kitty, WezTerm, xterm)
- agents: the built-in list (agents.FALLBACK), no default agent, no usage
  records (agents' own stores still count, agent_status)
- install hints: the command of the package manager found (apt, dnf, zypper,
  pacman), with that distribution's package name.

Programs are run as argv lists with bounded output; a command that waits at the end
runs through `bash -c` with every word quoted (shlex.join).
"""

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

NAME = "generic"
HOME = Path.home()
RADIUS = 12          # libadwaita's window corners

# libadwaita's palette (Adwaita named colours), light and dark.
ACCENTS = {"blue": "#3584e4", "teal": "#2190a4", "green": "#3a944a", "yellow": "#c88800", "orange": "#ed5b00",
           "red": "#e62d42", "pink": "#d56199", "purple": "#9141ac", "slate": "#6f8396"}
LIGHT = {"background": "#fafafb", "foreground": "#323233", "muted": "#77767b", "selection": "#dedddf",
         "red": "#e01b24", "yellow": "#e5a50a", "orange": "#ff7800", "green": "#2ec27e", "magenta": "#9141ac",
         "cyan": "#2190a4"}
DARK = {"background": "#222226", "foreground": "#ffffff", "muted": "#9a9996", "selection": "#3a3a3e",
        "red": "#ff7b63", "yellow": "#f8e45c", "orange": "#ffa348", "green": "#8ff0a4", "magenta": "#dc8add",
        "cyan": "#93ddc2"}

# Terminals: (program, how argv follows it).
TERMINALS = (("xdg-terminal-exec", []), ("kgx", ["--"]), ("ptyxis", ["--"]), ("gnome-terminal", ["--"]),
             ("konsole", ["-e"]), ("cosmic-term", ["--"]), ("xfce4-terminal", ["-x"]), ("foot", []), ("alacritty", ["-e"]),
             ("kitty", []), ("wezterm", ["start", "--"]), ("xterm", ["-e"]))

# Package names per package manager.
PACKAGES = {"vte4": {"apt": "gir1.2-vte-3.91", "dnf": "vte291-gtk4", "zypper": "typelib-1_0-Vte-3_91",
                     "pacman": "vte4"},
            "xdg-terminal-exec": {"pacman": "xdg-terminal-exec"}}
MANAGERS = (("apt", "sudo apt install {0}"), ("dnf", "sudo dnf install {0}"), ("zypper", "sudo zypper install {0}"),
            ("pacman", "sudo pacman -S {0}"))

_window = None


# --- theme ----------------------------------------------------------------------------------------

def _gsetting(key: str) -> str:
    import ai_core
    gsettings = shutil.which("gsettings")
    if gsettings is None:
        return ""
    out, ok = ai_core.read_bounded_output([gsettings, "get", "org.gnome.desktop.interface", key],
                                          max_bytes=1024, timeout=2)
    return out.decode("utf-8", "replace").strip().strip("'") if ok else ""


def theme_dir():
    return None             # the style is read on start (and on reload)


def theme_colors(path=None) -> dict:
    """libadwaita's colours for the system style; path: a TOML file instead (tests)."""
    if path is not None:
        import desktop_omarchy
        return desktop_omarchy.theme_colors(path)
    style = _adw_style()
    if style is not None:
        dark, accent = style
    else:
        dark = _gsetting("color-scheme") == "prefer-dark"
        accent = ACCENTS.get(_gsetting("accent-color"), ACCENTS["blue"])
    colors = dict(DARK if dark else LIGHT)
    colors["accent"] = accent
    return colors


def _adw_style():
    """(dark, accent hex) from libadwaita's style manager (the system's style, also through
    the desktop portal on KDE), or None before there is a display (tests, the watcher)."""
    try:
        import gi
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gdk
        if Gdk.Display.get_default() is None:
            return None
        manager = Adw.StyleManager.get_default()
        rgba = manager.get_accent_color_rgba()
        accent = "#%02x%02x%02x" % tuple(round(c * 255) for c in (rgba.red, rgba.green, rgba.blue))
        return manager.get_dark(), accent
    except (ImportError, ValueError, AttributeError):
        return None


def window_rounding() -> int:
    """The windows' corner radius: on Hyprland its own rounding (square on Omarchy unless a theme or
    the user rounds it), elsewhere libadwaita's."""
    hypr = _hyprland()
    rounding = hypr.window_rounding() if hypr is not None else None
    return RADIUS if rounding is None else rounding


def rounding_source() -> str:
    return "hyprland" if _hyprland() is not None else "desktop"


def corners_note() -> str:
    from i18n import _
    if _hyprland() is not None:
        return _("Corners of the window, its cards and the map's boxes. “Like windows” follows Hyprland's "
                 "window rounding.")
    return _("Your windows have the desktop's rounded corners.")


def stays_in_background() -> bool:
    """Closing quits, as other apps do (unless agents or downloads still run in it)."""
    return False


def decorated() -> bool:
    return True             # the desktop (or GTK) draws the title bar with its buttons


def header_moves_window() -> bool:
    """The header drags the window like a title bar (and double-click maximizes): on desktops whose
    windows are moved by hand. Not on a tiling one (Hyprland): there a drag would only float it."""
    return _hyprland() is None


# --- windows --------------------------------------------------------------------------------------

def attach_window(window):
    global _window
    _window = window


def _on_window(action):
    from gi.repository import GLib
    if _window is None:
        return False
    GLib.idle_add(lambda: action(_window) and False)
    return True


def focus_window(app_id: str) -> bool:
    return _on_window(lambda w: w.present())


def focus_process(pids: list[int]) -> bool:
    """Under Hyprland (any distribution) the compositor brings the program's window (or its
    terminal's) to the front; other programs' windows cannot be raised from here on most other
    desktops (Wayland)."""
    hypr = _hyprland()
    return hypr is not None and hypr.focus_process(pids)


def terminal_windows() -> dict:
    hypr = _hyprland()
    return hypr.terminal_windows() if hypr is not None else {}


def focus_terminal(instance) -> bool:
    hypr = _hyprland()
    return hypr is not None and hypr.focus_terminal(instance)


def windows() -> dict:
    """Under Hyprland its windows; other desktops do not tell (Wayland)."""
    hypr = _hyprland()
    return hypr.windows() if hypr is not None else {}


def _hyprland():
    """desktop_omarchy's window actions when the session is Hyprland (any distribution, not only
    Omarchy): Hyprland ignores a window's own maximize request (Omarchy suppresses the event for
    every window) and reports every tiled window as maximized, so ask the compositor itself."""
    if not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or shutil.which("hyprctl") is None:
        return None
    import desktop_omarchy
    return desktop_omarchy


def is_maximized(app_id: str):
    hypr = _hyprland()
    if hypr is not None:
        return hypr.is_maximized(app_id)
    return _window.is_maximized() if _window is not None else None


def maximize(app_id: str) -> bool:
    hypr = _hyprland()
    if hypr is not None and hypr.maximize(app_id):
        return True
    return _on_window(lambda w: w.maximize())



# --- terminals ------------------------------------------------------------------------------------

def _resolves(launcher: str) -> bool:
    try:
        return subprocess.run([launcher, "--print-id"], stdin=subprocess.DEVNULL, capture_output=True,
                              check=False).returncode == 0
    except OSError:
        return False


def terminal() -> list | None:
    """The terminal to start programs in: [program, argument before argv…], or None."""
    own = os.environ.get("TERMINAL", "")
    if own and re.fullmatch(r"[A-Za-z0-9._+-]{1,64}", own) and shutil.which(own):
        known = dict(TERMINALS).get(own, ["-e"])
        return [shutil.which(own), *known]
    for program, follow in TERMINALS:
        path = shutil.which(program)
        # It exits with an error when it finds no terminal entry, and a detached
        # start would hide that: then the next one on the list.
        if path and program == "xdg-terminal-exec" and not _resolves(path):
            continue
        if path:
            return [path, *follow]
    return None


def launch_app(argv: list) -> bool:
    """An app window of its own (LM Studio)."""
    try:
        subprocess.Popen([str(a) for a in argv], cwd=str(HOME), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    return True


def open_terminal(argv: list, cwd: str) -> bool:
    launcher = terminal()
    if launcher is None:
        return False
    try:
        subprocess.Popen([*launcher, *argv], cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    return True


def run_in_terminal(argv: list, env: dict | None = None) -> bool:
    """argv in a terminal that stays open until Enter (every word quoted for bash)."""
    from i18n import _
    words = (["env", *(f"{k}={v}" for k, v in env.items())] if env else []) + list(argv)
    prompt = _("Done. Press Enter to close.")
    script = f"{shlex.join(words)}; echo; read -r -p {shlex.quote(prompt)} _"
    return open_terminal(["bash", "-c", script], str(HOME))


def run_steps_in_terminal(steps: list) -> bool:
    """Several commands, one after the other while each succeeds, in one terminal that stays open
    until Enter (every word quoted for bash)."""
    from i18n import _
    steps = [list(map(str, s)) for s in steps if s]
    if not steps:
        return False
    prompt = _("Done. Press Enter to close.")
    script = " && ".join(shlex.join(s) for s in steps) + f"; echo; read -r -p {shlex.quote(prompt)} _"
    return open_terminal(["bash", "-c", script], str(HOME))


# --- agents ---------------------------------------------------------------------------------------

def agent_catalog():
    """The built-in list; glyphs from Omarchy's own font (not installed here) become the robot."""
    import agents
    return [(command, label, icon if font != "omarchy" else agents.ROBOT, "" if font == "omarchy" else font)
            for command, label, icon, font in agents.FALLBACK]


def default_agent() -> str:
    return ""


# A PC that also runs Omarchy keeps usage records per agent (plan, limits and when they reset, tokens per
# day) and the tool that refreshes them: used here too, read only, the way the Omarchy edition does.
OMARCHY_USAGE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "omarchy/agents/usage"
USAGE_TIMEOUT = 60


def usage_collector(command: str) -> str | None:
    """Omarchy's collector of this agent's usage: in Omarchy's bin folder, /usr/bin or anywhere on PATH."""
    if not re.fullmatch(r"[a-z0-9-]{1,64}", command):
        return None
    root = Path(os.environ.get("OMARCHY_PATH") or "/usr/share/omarchy")
    for folder in (root / "bin", Path("/usr/bin")):
        if (folder / f"omarchy-agent-usage-{command}").is_file():
            return str(folder / f"omarchy-agent-usage-{command}")
    return shutil.which(f"omarchy-agent-usage-{command}")


def usage_dir():
    return OMARCHY_USAGE if OMARCHY_USAGE.is_dir() else None


def has_usage_collector(command: str) -> bool:
    return usage_collector(command) is not None


USAGE_LIMIT = 4 * 1024 * 1024   # the most a collector may print


def refresh_usage(command: str) -> bool:
    """Fresh usage of this agent (blocking; run it on a thread): Omarchy's update tool where Omarchy is,
    else the collector itself, whose one JSON object becomes the record. No credential is read here."""
    collector = usage_collector(command)
    if collector is None:
        return False
    update = shutil.which("omarchy-agent-usage-update") if os.environ.get("OMARCHY_PATH") else None
    try:
        result = subprocess.run([update, command] if update else [collector], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=USAGE_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    if update:
        return True
    if len(result.stdout) > USAGE_LIMIT:
        return False
    try:
        record = json.loads(result.stdout)
    except ValueError:
        return False
    if not isinstance(record, dict):
        return False
    OMARCHY_USAGE.mkdir(parents=True, exist_ok=True)
    temporary = OMARCHY_USAGE / f".{command}.json.tmp"
    temporary.write_text(json.dumps(record) + "\n", encoding="utf-8")
    temporary.replace(OMARCHY_USAGE / f"{command}.json")
    return True


# --- texts that name the desktop -------------------------------------------------------------------

def text(key: str) -> str:
    from i18n import _
    return {
        "install_agent": _("Install it with its own installer (see the agent's website)."),
        "install_agent_first": _("Install one with its own installer (Claude Code, Codex or OpenCode to start with)."),
        "install_agent_short": _("Each agent has its own installer (see its website)."),
        "install_coding_agent": _("Claude Code, Codex or OpenCode, each with its own installer."),
        "install_terminal": _("Install a terminal app (Console, Konsole, …):"),
    }[key]


# --- packages -------------------------------------------------------------------------------------

def package_manager() -> str:
    return next((name for name, _cmd in MANAGERS if shutil.which(name)), "")


def install_command(package: str) -> str:
    """The command that installs one of the packages in PACKAGES ("" when unknown here)."""
    manager = package_manager()
    name = PACKAGES.get(package, {}).get(manager)
    template = dict(MANAGERS).get(manager)
    return template.format(name) if name and template else ""
