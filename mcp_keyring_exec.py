#!/usr/bin/env python3
"""Runtime lookup wrapper for stdio MCP servers using Linux Secret Service.

Usage:
    mcp_keyring_exec.py --ref VAR=keyring://ai-agents-map/<provider>/<entry> [--ref ...] -- <cmd> [args...]

Looks up each referenced secret via `secret-tool lookup` with a 5-second timeout,
injects the resolved environment variables strictly into the child process, and
execs the target MCP server without writing secrets to disk or argv.
"""

import os
import re
import shutil
import subprocess
import sys

SERVICE = "ai-agents-map"
TIMEOUT_SECONDS = 5
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,127}$")
KEYRING_URI_RE = re.compile(
    r"^keyring://ai-agents-map/([A-Za-z0-9_.-]{1,64})/([A-Za-z0-9_.-]{1,64})$"
)


def _fail(message: str) -> "NoReturn":
    sys.stderr.write(f"mcp_keyring_exec: {message}\n")
    raise SystemExit(1)


def _lookup(var: str, ref: str) -> str:
    match = KEYRING_URI_RE.fullmatch(ref)
    if not match:
        _fail(f"invalid keyring reference for {var}")
    provider, entry = match.group(1), match.group(2)
    tool = shutil.which("secret-tool")
    if not tool:
        _fail("secret-tool is not installed (install libsecret)")
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        _fail(
            f"lookup failed for {var} ({provider}/{entry}): no D-Bus session "
            "(DBUS_SESSION_BUS_ADDRESS is unset; unlock your keyring or run inside a desktop session)"
        )
    try:
        proc = subprocess.Popen(
            [tool, "lookup", "service", SERVICE, "provider", provider, "entry", entry],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out_b, _err_b = proc.communicate(timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        _fail(
            f"lookup timed out after {TIMEOUT_SECONDS}s for {var} ({provider}/{entry}); "
            "keyring may be locked or waiting on a prompt"
        )
    except OSError as exc:
        _fail(f"lookup failed for {var} ({provider}/{entry}): {exc}")
    if len(out_b) > 64 * 1024:
        _fail(f"lookup output too large for {var} ({provider}/{entry})")
    secret = out_b.decode("utf-8", errors="replace").rstrip("\r\n")
    if proc.returncode != 0 or not secret:
        _fail(
            f"lookup failed for {var} ({provider}/{entry}): entry not found or keyring locked"
        )
    return secret


def main(argv: list[str]) -> int:
    refs: list[tuple[str, str]] = []
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--":
            idx += 1
            break
        if arg == "--ref":
            if idx + 1 >= len(argv):
                _fail("missing value after --ref")
            pair = argv[idx + 1]
            idx += 2
            var, sep, ref = pair.partition("=")
            if not sep or not ENV_NAME_RE.fullmatch(var):
                _fail(f"invalid --ref variable name: {var!r}")
            if not KEYRING_URI_RE.fullmatch(ref):
                _fail(f"invalid --ref keyring URI for {var}")
            refs.append((var, ref))
        else:
            _fail(f"unexpected argument: {arg!r}")
    else:
        _fail("missing '--' separator before command")

    cmd = argv[idx:]
    if not cmd or not cmd[0]:
        _fail("missing target MCP command after '--'")

    env = os.environ.copy()
    for var, ref in refs:
        env[var] = _lookup(var, ref)

    os.execvpe(cmd[0], cmd, env)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
