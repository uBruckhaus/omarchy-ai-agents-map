"""Linux Secret Service (libsecret / secret-tool) keyring helpers for MCP credentials.

Secrets are stored in the user's keyring with structured attributes:
    service = "ai-agents-map"
    provider = <server or provider name>
    entry = <credential or field name>

New keyring-backed agent configs, diff previews, and their backups store only
the opaque reference URI ``keyring://ai-agents-map/<provider>/<entry>`` (or a
runtime lookup wrapper command for stdio servers), never the secret itself.
Replacing an existing plaintext server retains the previous file in Undo's
backup so Undo can still restore it.
"""

import os
import re
import selectors
import shutil
import subprocess
import sys
import threading
import time

SERVICE = "ai-agents-map"
TIMEOUT_SECONDS = 5
MAX_LOOKUP_BYTES = 64 * 1024
MAX_SEARCH_BYTES = 256 * 1024
MAX_STDERR_BYTES = 64 * 1024
ATTR_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,127}$")
KEYRING_URI_RE = re.compile(
    r"^keyring://ai-agents-map/([A-Za-z0-9_.-]{1,64})/([A-Za-z0-9_.-]{1,64})$"
)
KEYRING_EMBEDDED_RE = re.compile(
    r"keyring://ai-agents-map/[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,64}"
)
BLOCKED_ENV_VARS = frozenset({
    "PATH", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "LD_PRELOAD", "LD_LIBRARY_PATH",
})
_STORE_LOCKS: dict[str, threading.Lock] = {}
_STORE_LOCKS_GUARD = threading.Lock()


class KeyringError(RuntimeError):
    """Raised when Linux Secret Service cannot be reached or an entry fails."""


def store_lock(ref: str) -> threading.Lock:
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(ref)
        if lock is None:
            lock = threading.Lock()
            _STORE_LOCKS[ref] = lock
        return lock
    """Raised when Linux Secret Service cannot be reached or an entry fails."""


def is_ref(value) -> bool:
    """True when value is an opaque keyring://ai-agents-map/<provider>/<entry> URI."""
    return isinstance(value, str) and bool(KEYRING_URI_RE.fullmatch(value))


def contains_ref(value) -> bool:
    """True when value is or embeds a keyring://ai-agents-map/... URI."""
    return isinstance(value, str) and bool(KEYRING_EMBEDDED_RE.search(value))


def parse_ref(ref: str) -> tuple[str, str]:
    """Return (provider, entry) for a keyring URI, or raise ValueError."""
    if not isinstance(ref, str):
        raise ValueError("Invalid keyring reference")
    match = KEYRING_URI_RE.fullmatch(ref.strip())
    if not match:
        raise ValueError(f"Invalid keyring reference: {ref!r}")
    return match.group(1), match.group(2)


def make_ref(provider: str, entry: str) -> str:
    """Build a validated keyring://ai-agents-map/<provider>/<entry> URI."""
    if not isinstance(provider, str) or not ATTR_RE.fullmatch(provider):
        raise ValueError("Keyring provider must use 1-64 characters: letters, digits, - _ .")
    if not isinstance(entry, str) or not ATTR_RE.fullmatch(entry):
        raise ValueError("Keyring entry name must use 1-64 characters: letters, digits, - _ .")
    return f"keyring://{SERVICE}/{provider}/{entry}"


def _require_secret_tool() -> str:
    tool = shutil.which("secret-tool")
    if not tool:
        raise KeyringError(
            "Keyring unavailable: secret-tool is not installed (install libsecret)."
        )
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        raise KeyringError(
            "Keyring unavailable: no D-Bus session (DBUS_SESSION_BUS_ADDRESS is unset; "
            "unlock your keyring or run inside a desktop session)."
        )
    return tool


def _run_bounded(cmd: list[str], *, input_text: str | None = None,
                 max_stdout: int = MAX_LOOKUP_BYTES,
                 max_stderr: int = MAX_STDERR_BYTES) -> tuple[int, str, str]:
    """Run secret-tool with incremental bounded I/O on stdin/stdout/stderr and a shared deadline."""
    deadline = time.monotonic() + TIMEOUT_SECONDS
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stderr is not None
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, ("out", max_stdout))
    sel.register(proc.stderr, selectors.EVENT_READ, ("err", max_stderr))
    in_buf = input_text.encode("utf-8") if input_text is not None else b""
    in_off = 0
    if proc.stdin is not None:
        if in_buf:
            os.set_blocking(proc.stdin.fileno(), False)
            sel.register(proc.stdin, selectors.EVENT_WRITE, ("in", 0))
        else:
            proc.stdin.close()

    bufs = {"out": bytearray(), "err": bytearray()}
    try:
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, TIMEOUT_SECONDS)
            for key, _ in sel.select(timeout=remaining):
                name, limit = key.data
                if name == "in":
                    try:
                        written = os.write(key.fileobj.fileno(), in_buf[in_off:in_off + 4096])
                        in_off += written
                    except (BrokenPipeError, BlockingIOError):
                        if isinstance(sys.exc_info()[1], BrokenPipeError):
                            sel.unregister(key.fileobj)
                            key.fileobj.close()
                        continue
                    if in_off >= len(in_buf):
                        sel.unregister(key.fileobj)
                        key.fileobj.close()
                    continue
                chunk = os.read(key.fileobj.fileno(), 4096)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                bufs[name].extend(chunk)
                if len(bufs[name]) > limit:
                    raise KeyringError(f"Keyring output exceeded {limit} bytes limit.")
        remaining = max(0.05, deadline - time.monotonic())
        code = proc.wait(timeout=remaining)
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        raise
    finally:
        sel.close()
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        proc.stdout.close()
        proc.stderr.close()

    return (
        code,
        bufs["out"].decode("utf-8", errors="replace"),
        bufs["err"].decode("utf-8", errors="replace"),
    )


def store(provider: str, entry: str, secret: str, label: str = "") -> str:
    """Store a secret in Linux Secret Service via stdin and return its reference URI."""
    ref = make_ref(provider, entry)
    if not isinstance(secret, str) or not secret or "\0" in secret or len(secret) > 8192:
        raise ValueError("Secret value must be non-empty and at most 8192 characters without NUL bytes")
    tool = _require_secret_tool()
    display_label = (label or f"AI Agents Map: {provider}/{entry}").replace("\n", " ").replace("\r", " ")[:120]
    try:
        code, _out, err = _run_bounded(
            [
                tool, "store",
                "--label", display_label,
                "service", SERVICE,
                "provider", provider,
                "entry", entry,
            ],
            input_text=secret,
            max_stdout=MAX_STDERR_BYTES,
        )
    except subprocess.TimeoutExpired as exc:
        raise KeyringError(
            f"Keyring store timed out after {TIMEOUT_SECONDS}s (keyring may be locked or waiting on a prompt)."
        ) from exc
    except OSError as exc:
        raise KeyringError(f"Keyring store failed: {exc}") from exc
    if code != 0:
        detail = err.strip().splitlines()
        msg = detail[-1][:160] if detail else f"exit code {code}"
        raise KeyringError(f"Keyring store failed for {provider}/{entry}: {msg}")
    return ref


def lookup(ref: str) -> str:
    """Look up a secret by its keyring URI with a short timeout and bounded output."""
    provider, entry = parse_ref(ref)
    tool = _require_secret_tool()
    try:
        code, out, err = _run_bounded(
            [tool, "lookup", "service", SERVICE, "provider", provider, "entry", entry],
            max_stdout=MAX_LOOKUP_BYTES,
        )
    except subprocess.TimeoutExpired as exc:
        raise KeyringError(
            f"Keyring lookup timed out after {TIMEOUT_SECONDS}s for {provider}/{entry} "
            "(keyring may be locked or waiting on a prompt)."
        ) from exc
    except OSError as exc:
        raise KeyringError(f"Keyring lookup failed for {provider}/{entry}: {exc}") from exc
    secret = out.rstrip("\r\n")
    if code != 0 or not secret:
        detail = err.strip().splitlines()
        msg = detail[-1][:160] if detail else "entry not found or keyring locked"
        raise KeyringError(f"Keyring lookup failed for {provider}/{entry}: {msg}")
    return secret


def list_entries() -> list[dict]:
    """List existing ai-agents-map keyring entries without reading secret values."""
    tool = _require_secret_tool()
    try:
        code, out, err = _run_bounded(
            [tool, "search", "--all", "service", SERVICE],
            max_stdout=MAX_SEARCH_BYTES,
            max_stderr=MAX_SEARCH_BYTES,
        )
    except subprocess.TimeoutExpired as exc:
        raise KeyringError(
            f"Keyring search timed out after {TIMEOUT_SECONDS}s (keyring may be locked or waiting on a prompt)."
        ) from exc
    except OSError as exc:
        raise KeyringError(f"Keyring search failed: {exc}") from exc
    # Upstream secret-tool writes item attributes to stderr (and secrets to stdout).
    # Parse only stderr so secret values on stdout are never parsed as metadata.
    entries = _parse_search_output(err)
    if code not in (0, 1):
        detail = err.strip().splitlines()
        msg = detail[-1][:160] if detail else f"exit code {code}"
        raise KeyringError(f"Keyring search failed: {msg}")
    if code == 1 and not entries and any(line.startswith("secret-tool:") for line in err.splitlines()):
        detail = err.strip().splitlines()
        raise KeyringError(f"Keyring search failed: {detail[-1][:160]}")
    return entries


def _parse_search_output(text: str) -> list[dict]:
    """Parse `secret-tool search --all` output into metadata dicts (never storing secrets)."""
    items = []
    current = {}

    def flush():
        provider = current.get("provider", "")
        entry = current.get("entry", "")
        if ATTR_RE.fullmatch(provider) and ATTR_RE.fullmatch(entry):
            items.append({
                "ref": make_ref(provider, entry),
                "provider": provider,
                "entry": entry,
                "label": current.get("label", ""),
            })

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            if current:
                flush()
                current = {}
            continue
        key, sep, value = line.partition(" = ")
        if not sep:
            continue
        if key == "secret":
            continue
        if key == "label":
            current["label"] = value[:120]
        elif key == "attribute.provider":
            current["provider"] = value
        elif key == "attribute.entry":
            current["entry"] = value
    if current:
        flush()

    seen = {}
    for item in items:
        seen[item["ref"]] = item
    return sorted(seen.values(), key=lambda x: (x["provider"].lower(), x["entry"].lower()))


def entry_refs(entry: dict) -> dict[str, list[tuple[str, str]]]:
    """Return {'env': [(k, v), ...], 'headers': [(k, v), ...]} for keyring references in entry."""
    return {
        "env": [(k, v) for k, v in (entry.get("env") or {}).items() if contains_ref(v)],
        "headers": [(k, v) for k, v in (entry.get("headers") or {}).items() if contains_ref(v)],
    }


def has_refs(entry: dict) -> bool:
    """True if any env, header, or arg value in entry contains a keyring reference."""
    refs = entry_refs(entry)
    args_have = any(contains_ref(a) for a in (entry.get("args") or []))
    return bool(refs["env"] or refs["headers"] or args_have)


def is_wrapped_entry(entry: dict) -> bool:
    """True when entry is already a persisted mcp_keyring_exec.py wrapper command."""
    if entry.get("transport") != "stdio":
        return False
    args = entry.get("args") or []
    return any(isinstance(a, str) and a.endswith("mcp_keyring_exec.py") for a in args[:2]) and "--" in args


def resolve_entry(entry: dict, approved_refs: set[str] | None = None) -> dict:
    """Return a copy of entry with approved keyring references resolved in memory (for live Test only)."""
    if not has_refs(entry) or is_wrapped_entry(entry):
        return entry
    if approved_refs is None:
        raise KeyringError("Keyring reference resolution requires explicit user authorization.")
    if entry.get("transport") != "stdio" or entry_refs(entry)["headers"]:
        raise KeyringError(f"Keyring references are unsupported for {entry.get('transport', 'remote')} servers.")

    def _resolve(v):
        if is_ref(v):
            if v not in approved_refs:
                raise KeyringError(f"Unapproved keyring reference: {v}")
            return lookup(v)
        if contains_ref(v):
            raise KeyringError("Embedded keyring references are not supported.")
        return v

    env = {k: _resolve(v) for k, v in (entry.get("env") or {}).items()}
    return {**entry, "env": env}
