"""Confined filesystem paths and live Agent Client Protocol (ACP) permission broker."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import stat
import threading
import time
from pathlib import Path
from typing import Callable

from project_supervisor import ProjectError

CREDENTIAL_BASENAMES = frozenset({"auth.json", ".credentials.json", "credentials.json"})
READ_ONLY_KINDS = frozenset({"read", "search", "think"})
EDIT_KINDS = frozenset({"edit", "delete", "move"})
VALID_DECISIONS = frozenset({"allow_once", "allow_for_run", "deny"})

_SAFE_COMMAND_PREFIXES = (
    "cargo build", "cargo test", "cargo check", "cargo clippy", "cargo fmt",
    "flutter test", "flutter analyze", "flutter pub get", "flutter build",
    "dart test", "dart analyze", "dart format", "dart pub get",
    "npm test", "npm run test", "npm run build",
    "pnpm test", "pnpm run build",
    "make",
    "python3 -m unittest", "python3 -m pytest", "pytest",
    "git status", "git diff", "git log", "git show", "git add", "git commit", "git rev-parse", "git branch",
)

_GIT_PUSH_RE = re.compile(r"(^|[;&|]\s*|\s)git\s+(?:-[Cc]\s+\S+\s+)*push(?:\s|$)")
_PRIVILEGE_ESCAPE_RE = re.compile(
    r"(^|[;&|]\s*)(?:sudo|pkexec|doas|su|chroot|nsenter)\b|rm\s+-rf\s+/(\s|$)"
)


def _resolve_with_existing_ancestor(target: str) -> str:
    current = os.path.normpath(target)
    suffix: list[str] = []
    while True:
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            parent = os.path.dirname(current)
            if parent == current:
                break
            suffix.append(os.path.basename(current))
            current = parent
            continue
        except OSError:
            raise ProjectError("acp_path_forbidden") from None
        if stat.S_ISLNK(st.st_mode) or True:
            resolved = os.path.realpath(current)
            return os.path.normpath(os.path.join(resolved, *reversed(suffix))) if suffix else os.path.normpath(resolved)
    return os.path.normpath(target)


def resolve_confined_path(project_root: str, requested_path: str, *, write: bool = False) -> Path:
    """Resolve `requested_path` inside canonical `project_root`; reject escapes, symlinks out of root,
    credential basenames, and `.git` internal writes."""
    if not isinstance(project_root, str) or not isinstance(requested_path, str) \
            or not project_root or not requested_path or "\0" in project_root or "\0" in requested_path:
        raise ProjectError("acp_path_forbidden")
    try:
        canonical_root = os.path.realpath(project_root, strict=True)
    except OSError:
        raise ProjectError("acp_path_forbidden") from None
    if not os.path.isdir(canonical_root):
        raise ProjectError("acp_path_forbidden")

    candidate = os.path.normpath(requested_path) if os.path.isabs(requested_path) \
        else os.path.normpath(os.path.join(canonical_root, requested_path))
    resolved = _resolve_with_existing_ancestor(candidate)
    try:
        common = os.path.commonpath([canonical_root, resolved])
    except ValueError:
        raise ProjectError("acp_path_forbidden") from None
    if common != canonical_root:
        raise ProjectError("acp_path_forbidden")

    # Reject any pre-existing symlink along existing path components inside root that could redirect.
    if resolved != canonical_root:
        rel = os.path.relpath(resolved, canonical_root)
        parts = Path(rel).parts
        if ".." in parts:
            raise ProjectError("acp_path_forbidden")
        base = Path(resolved).name
        if base in CREDENTIAL_BASENAMES:
            raise ProjectError("acp_path_forbidden")
        if write and ".git" in parts:
            raise ProjectError("acp_path_forbidden")
    elif os.path.basename(resolved) in CREDENTIAL_BASENAMES:
        raise ProjectError("acp_path_forbidden")
    return Path(resolved)


def normalized_kind(tool_call: dict) -> str:
    raw = str(tool_call.get("kind") or "").strip().lower()
    if raw:
        return raw
    title = str(tool_call.get("title") or "").strip().lower()
    if "read" in title or "grep" in title:
        return "read"
    if "edit" in title or "write" in title:
        return "edit"
    if any(tok in title for tok in ("bash", "shell", "exec", "command")):
        return "execute"
    return "other"


def command_text(tool_call: dict) -> str | None:
    raw_input = tool_call.get("rawInput")
    if isinstance(raw_input, dict):
        for key in ("command", "cmd", "script"):
            v = raw_input.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
        if isinstance(raw_input.get("argv"), list):
            return " ".join(str(x) for x in raw_input["argv"]).strip() or None
    elif isinstance(raw_input, str) and raw_input.strip():
        return raw_input.strip()
    title = str(tool_call.get("title") or "").strip()
    return title or None


_UNSAFE_ARG_FLAGS = frozenset({
    "-f", "--file", "--makefile",
    "-c", "-C", "--config", "--config-env", "--exec-path", "--git-dir", "--work-tree",
    "--output", "--ext-diff", "--textconv", "-e", "--eval",
})


def _is_known_safe_command(cmd: str) -> bool:
    trimmed = cmd.strip()
    if not trimmed or any(tok in trimmed for tok in ("\n", "&&", "||", ";", "|", "`", "$(", ">", "<")):
        return False
    try:
        tokens = shlex.split(trimmed)
    except ValueError:
        return False
    if not tokens:
        return False
    matched_len = 0
    for prefix in _SAFE_COMMAND_PREFIXES:
        parts = prefix.split()
        if tokens[:len(parts)] == parts and len(parts) > matched_len:
            matched_len = len(parts)
    if matched_len == 0:
        return False
    for arg in tokens[matched_len:]:
        flag = arg.split("=", 1)[0]
        if flag in _UNSAFE_ARG_FLAGS:
            return False
        # Reject single-letter flag bundles like -fMakefile or -C/other
        if len(arg) > 2 and arg.startswith("-") and not arg.startswith("--") and arg[:2] in ("-f", "-c", "-C", "-e"):
            return False
    return True


_SHELL_WRAPPERS = frozenset({
    "sh", "bash", "zsh", "fish", "dash", "ksh", "csh", "tcsh", "eval", "env", "xargs", "nohup",
})
_SENSITIVE_PATH_PARTS = (".ssh", ".gnupg", ".aws", ".kube", "auth.json", ".credentials.json", "credentials.json")


_AUTONOMOUS_EXTRA_PREFIXES = (
    "rg", "fd", "ls", "find", "cat", "head", "tail", "wc", "diff", "mkdir", "touch",
    "tools/test-changed", "./tools/test-changed", "./build.sh", "./install.sh",
)


def _is_project_confined_command(cmd: str, allowed_roots: tuple[str, ...]) -> bool:
    """Narrow allowlist + path-confinement check for `project-autonomous` + `auto_in_project`:
    only permits curated safe/build/test/inspection prefixes (never arbitrary executables,
    package installers, network URLs, shell wrappers, or paths escaping `allowed_roots`)."""
    trimmed = cmd.strip()
    if not trimmed or "://" in trimmed or any(tok in trimmed for tok in ("\n", "&&", "||", ";", "|", "`", "$(", ">", "<")):
        return False
    try:
        tokens = shlex.split(trimmed)
    except ValueError:
        return False
    if not tokens:
        return False
    # Must match either a curated safe prefix or a narrow in-project inspection/script prefix.
    allowed_prefix = False
    for prefix in (*_SAFE_COMMAND_PREFIXES, *_AUTONOMOUS_EXTRA_PREFIXES):
        parts = prefix.split()
        if tokens[:len(parts)] == parts:
            allowed_prefix = True
            break
    if not allowed_prefix:
        return False
    prog = os.path.basename(tokens[0]).lower()
    if prog in _SHELL_WRAPPERS:
        return False
    for tok in tokens[1:]:
        flag = tok.split("=", 1)[0]
        if flag in _UNSAFE_ARG_FLAGS or flag in ("-c", "-e", "--eval"):
            return False
        if tok.startswith("~") or any(part in tok for part in _SENSITIVE_PATH_PARTS):
            return False
        candidate = tok.split("=", 1)[1] if (tok.startswith("-") and "=" in tok) else ("" if tok.startswith("-") else tok)
        if candidate and (candidate.startswith("/") or candidate.startswith("..") or "/" in candidate):
            ok = False
            for root in allowed_roots:
                try:
                    resolve_confined_path(root, candidate, write=False)
                    ok = True
                    break
                except ProjectError:
                    continue
            if not ok:
                return False
    return True


def _referenced_paths(tool_call: dict) -> list[str]:
    out: list[str] = []
    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict) and isinstance(loc.get("path"), str) and loc["path"]:
                out.append(loc["path"])
    raw_input = tool_call.get("rawInput")
    if isinstance(raw_input, dict):
        for key in ("path", "file_path", "target", "destination"):
            v = raw_input.get(key)
            if isinstance(v, str) and v:
                out.append(v)
    return out


def _canonical(value):
    if isinstance(value, dict):
        return {str(k): _canonical(value[k]) for k in sorted(value, key=lambda x: str(x))}
    if isinstance(value, list):
        return [_canonical(x) for x in value]
    return value


class AcpPermissionBroker:
    """Evaluates ACP `session/request_permission` and `terminal/*` requests against Project Center policy."""

    def __init__(self, *, access: str, role: str, phase: str, allow_push: bool,
                 effective_cwd: str, headless: bool = False,
                 extra_paths: tuple[str, ...] | list[str] = (),
                 escalation_policy: str = "ask",
                 terminal_sandbox_enforced: bool = False,
                 on_permission_change: Callable[[dict | None], None] | None = None,
                 escalation_timeout: float = 300.0):
        self.access = access
        self.role = role
        self.phase = phase
        self.allow_push = bool(allow_push)
        self.effective_cwd = effective_cwd
        self.extra_paths = tuple(p for p in (extra_paths or ()) if isinstance(p, str) and p.strip())
        self.escalation_policy = escalation_policy if escalation_policy in ("ask", "auto_in_project", "skip_and_report") else "ask"
        self.terminal_sandbox_enforced = bool(terminal_sandbox_enforced)
        self.headless = bool(headless)
        self.on_permission_change = on_permission_change
        self.escalation_timeout = escalation_timeout
        self._allowed_keys: set[str] = set()
        self._lock = threading.Lock()
        self._cancelled = False
        self._pending_wait: dict | None = None
        self.pending: dict | None = None

    @property
    def can_edit_in_project(self) -> bool:
        return (self.phase != "planning" and self.role != "reviewer"
                and self.access in ("project-edit", "project-commands", "project-autonomous"))

    def _path_allowed(self, candidate: str, *, write: bool) -> bool:
        for root in (self.effective_cwd, *self.extra_paths):
            try:
                resolve_confined_path(root, candidate, write=write)
                return True
            except ProjectError:
                continue
        return False

    @staticmethod
    def _scope_key(tool_call: dict, kind: str) -> str:
        paths = sorted(os.path.normpath(p) for p in _referenced_paths(tool_call))
        payload = {
            "kind": kind,
            "name": str(tool_call.get("name") or "").strip(),
            "title": str(tool_call.get("title") or "").strip(),
            "command": command_text(tool_call) or "",
            "paths": paths,
            "rawInput": _canonical(tool_call.get("rawInput")),
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    @staticmethod
    def _wire_outcome(decision: str, options: list) -> dict:
        def pick(preferred_kinds: tuple[str, ...]) -> str | None:
            for want in preferred_kinds:
                for opt in options:
                    if isinstance(opt, dict) and opt.get("kind") == want and isinstance(opt.get("optionId"), str):
                        return opt["optionId"]
            return None

        if decision == "deny":
            opt_id = pick(("reject_once", "reject_always"))
            if opt_id is None:
                return {"outcome": {"outcome": "cancelled"}}
            return {"outcome": {"outcome": "selected", "optionId": opt_id}}
        # Never map allow_once or allow_for_run to wire allow_always.
        opt_id = pick(("allow_once",))
        if opt_id is None:
            return {"outcome": {"outcome": "cancelled"}}
        return {"outcome": {"outcome": "selected", "optionId": opt_id}}

    def evaluate(self, params: dict) -> dict:
        """Synchronously evaluate tool permission, blocking on interactive escalation if needed."""
        tool_call = dict(params.get("toolCall") or {}) if isinstance(params.get("toolCall"), dict) else {}
        options = params.get("options") if isinstance(params.get("options"), list) else []
        kind = normalized_kind(tool_call)
        is_write = kind in EDIT_KINDS

        for candidate in _referenced_paths(tool_call):
            if not self._path_allowed(candidate, write=is_write):
                return {"response": self._wire_outcome("deny", options),
                        "decision": "deny", "reason": "acp_path_forbidden"}

        if self.phase == "planning" or self.role == "reviewer" or self.access == "read-only":
            dec = "allow_once" if kind in READ_ONLY_KINDS else "deny"
            return {"response": self._wire_outcome(dec, options),
                    "decision": dec,
                    "reason": "policy_allowed" if dec == "allow_once" else "read_only_policy"}

        if kind in READ_ONLY_KINDS:
            return {"response": self._wire_outcome("allow_once", options),
                    "decision": "allow_once", "reason": "policy_allowed"}

        if is_write and self.can_edit_in_project:
            return {"response": self._wire_outcome("allow_once", options),
                    "decision": "allow_once", "reason": "policy_allowed"}

        if kind == "execute":
            if self.access not in ("project-commands", "project-autonomous"):
                return {"response": self._wire_outcome("deny", options),
                        "decision": "deny", "reason": "commands_disabled"}
            cmd = command_text(tool_call) or ""
            if _PRIVILEGE_ESCAPE_RE.search(cmd):
                return {"response": self._wire_outcome("deny", options),
                        "decision": "deny", "reason": "command_forbidden"}
            unattended_ok = (self.access == "project-commands"
                             or (self.access == "project-autonomous" and self.terminal_sandbox_enforced))
            if _GIT_PUSH_RE.search(cmd):
                if not self.allow_push:
                    return {"response": self._wire_outcome("deny", options),
                            "decision": "deny", "reason": "git_push_disabled"}
                if unattended_ok:
                    return {"response": self._wire_outcome("allow_once", options),
                            "decision": "allow_once", "reason": "push_allowed"}
            elif unattended_ok and _is_known_safe_command(cmd):
                return {"response": self._wire_outcome("allow_once", options),
                        "decision": "allow_once", "reason": "safe_command_allowed"}
            elif (self.access == "project-autonomous"
                  and self.escalation_policy == "auto_in_project"
                  and self.terminal_sandbox_enforced
                  and _is_project_confined_command(cmd, (self.effective_cwd, *self.extra_paths))):
                return {"response": self._wire_outcome("allow_once", options),
                        "decision": "allow_once", "reason": "autonomous_project_allowed"}
            if self.escalation_policy == "skip_and_report":
                return {"response": self._wire_outcome("deny", options),
                        "decision": "deny", "reason": "skipped_unattended"}

        scope = self._scope_key(tool_call, kind)
        with self._lock:
            if scope in self._allowed_keys:
                return {"response": self._wire_outcome("allow_for_run", options),
                        "decision": "allow_for_run", "reason": "allowed_for_run"}
            if self._cancelled or self.headless:
                return {"response": self._wire_outcome("deny", options),
                        "decision": "deny", "reason": "headless_policy_denied"}
            if self._pending_wait is not None:
                return {"response": self._wire_outcome("deny", options),
                        "decision": "deny", "reason": "permission_busy"}
            req_id = secrets.token_hex(8)
            event = threading.Event()
            cmd = command_text(tool_call)
            paths = _referenced_paths(tool_call)
            req = {
                "id": req_id,
                "kind": kind,
                "title": str(tool_call.get("title") or kind)[:200],
                "command": cmd[:500] if isinstance(cmd, str) else None,
                "paths": [str(p)[:300] for p in paths[:8]],
                "created_at": time.time(),
            }
            wait_state = {"id": req_id, "event": event, "decision": "deny"}
            self._pending_wait = wait_state
            self.pending = req

        self._notify(req)
        cleared_here = False
        try:
            answered = event.wait(timeout=self.escalation_timeout)
            with self._lock:
                dec = wait_state["decision"] if answered and not self._cancelled else "deny"
                if dec == "allow_for_run":
                    self._allowed_keys.add(scope)
                if self._pending_wait is wait_state:
                    self._pending_wait = None
                    self.pending = None
                    cleared_here = True
        finally:
            if cleared_here:
                self._notify(None)

        return {
            "response": self._wire_outcome(dec, options),
            "decision": dec,
            "reason": "user_denied" if dec == "deny" else "user_allowed",
        }

    def reply(self, request_id: str, decision: str) -> bool:
        """Deliver host user decision for `request_id`."""
        if decision not in VALID_DECISIONS:
            raise ProjectError("invalid", "Invalid permission decision")
        with self._lock:
            ws = self._pending_wait
            if ws is None or ws["id"] != request_id:
                return False
            ws["decision"] = decision
            ws["event"].set()
            return True

    def cancel_all(self) -> None:
        with self._lock:
            self._cancelled = True
            ws = self._pending_wait
            if ws is not None:
                ws["decision"] = "deny"
                ws["event"].set()
            self._pending_wait = None
            self.pending = None

    def _notify(self, value: dict | None) -> None:
        cb = self.on_permission_change
        if cb is not None:
            try:
                cb(dict(value) if isinstance(value, dict) else None)
            except Exception:
                pass
