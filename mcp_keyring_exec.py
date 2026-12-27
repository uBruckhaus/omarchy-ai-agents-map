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
import selectors
import shutil
import subprocess
import sys
import time

SERVICE = "ai-agents-map"
TIMEOUT_SECONDS = 5
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,127}$")
KEYRING_URI_RE = re.compile(
    r"^keyring://ai-agents-map/([A-Za-z0-9_.-]{1,64})/([A-Za-z0-9_.-]{1,64})$"
)


def _fail(message: str) -> "NoReturn":
    sys.stderr.write(f"mcp_keyring_exec: {message}\n")
    raise SystemExit(1)


def _find_secret_tool() -> str | None:
    for candidate in ("/usr/bin/secret-tool", "/bin/secret-tool", "/usr/local/bin/secret-tool"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("secret-tool")


def _lookup(var: str, ref: str) -> str:
    match = KEYRING_URI_RE.fullmatch(ref)
    if not match:
        _fail(f"invalid keyring reference for {var}")
    provider, entry = match.group(1), match.group(2)
    tool = _find_secret_tool()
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
        assert proc.stdout is not None and proc.stderr is not None
        sel = selectors.DefaultSelector()
        sel.register(proc.stdout, selectors.EVENT_READ, ("out", 64 * 1024))
        sel.register(proc.stderr, selectors.EVENT_READ, ("err", 16 * 1024))
        bufs = {"out": bytearray(), "err": bytearray()}
        deadline = time.monotonic() + TIMEOUT_SECONDS
        try:
            while sel.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    proc.kill()
                    proc.wait()
                    raise subprocess.TimeoutExpired(tool, TIMEOUT_SECONDS)
                for key, _ in sel.select(timeout=remaining):
                    name, limit = key.data
                    chunk = os.read(key.fileobj.fileno(), 4096)
                    if not chunk:
                        sel.unregister(key.fileobj)
                        continue
                    bufs[name].extend(chunk)
                    if len(bufs[name]) > limit:
                        proc.kill()
                        proc.wait()
                        _fail(f"lookup output too large for {var} ({provider}/{entry})")
            code = proc.wait(timeout=max(0.05, deadline - time.monotonic()))
        except BaseException:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            raise
        finally:
            sel.close()
            proc.stdout.close()
            proc.stderr.close()
    except subprocess.TimeoutExpired:
        _fail(
            f"lookup timed out after {TIMEOUT_SECONDS}s for {var} ({provider}/{entry}); "
            "keyring may be locked or waiting on a prompt"
        )
    except OSError as exc:
        _fail(f"lookup failed for {var} ({provider}/{entry}): {exc}")
    secret = bufs["out"].decode("utf-8", errors="replace").rstrip("\r\n")
    if code != 0 or not secret:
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
