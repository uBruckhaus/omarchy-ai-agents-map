"""Safe, shell-free Git inspection, diff/commit/push/discard, and isolated per-run worktrees."""

from __future__ import annotations

import math
import os
import re
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

from project_supervisor import ProjectError

MAX_DIFF_BYTES = 256 * 1024
MAX_OUTPUT_BYTES = 512 * 1024
MAX_STDERR_BYTES = 32 * 1024
DEFAULT_TIMEOUT = 15.0

_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_WORKTREE_BRANCH_RE = re.compile(r"^maprisma/[0-9a-f]{6,16}-[0-9a-f]{6,16}$")
_SHORT_HEX_RE = re.compile(r"^[0-9a-f]{6,32}$")
_UNSAFE_CONFIG_GET_PATTERN = (
    r"^(filter\..*\.(smudge|clean|process)"
    r"|diff\..*\.(command|textconv)"
    r"|merge\..*\.driver"
    r"|hook\..*\.command"
    r"|credential\.(helper|.*\.helper)"
    r"|remote\..*\.(receivepack|uploadpack|vcs)"
    r"|gpg\.(program|.*\.program|ssh\.defaultkeycommand)"
    r"|core\.(gitproxy|sshcommand|askpass))$"
)
_UNSAFE_CONFIG_RE = re.compile(
    r"^(?:filter\..*\.(?:smudge|clean|process)"
    r"|diff\..*\.(?:command|textconv)"
    r"|merge\..*\.driver"
    r"|hook\..*\.command"
    r"|remote\..*\.(?:receivepack|uploadpack|vcs)"
    r"|core\.(?:gitProxy|sshCommand|askPass))$",
    re.IGNORECASE | re.DOTALL,
)
_UNSAFE_LOCAL_CONFIG_RE = re.compile(
    r"^(?:gpg\.program|gpg\..*\.program|gpg\.ssh\.defaultKeyCommand)$",
    re.IGNORECASE | re.DOTALL,
)
_UNSAFE_PUSH_LOCAL_CONFIG_RE = re.compile(
    r"^credential\.(?:helper|.*\.helper)$",
    re.IGNORECASE | re.DOTALL,
)

_BASE_ENV_KEYS = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "TMPDIR", "TEMP", "TMP", "TZ")
_PUSH_ENV_KEYS = _BASE_ENV_KEYS + (
    "SSH_AUTH_SOCK", "GIT_ASKPASS", "GH_TOKEN", "GITHUB_TOKEN",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "no_proxy",
)


def _git_env(source: dict | None = None, *, push: bool = False) -> dict[str, str]:
    raw = os.environ if source is None else source
    allowed = set(_PUSH_ENV_KEYS if push else _BASE_ENV_KEYS)
    env = {
        k: v for k, v in raw.items()
        if isinstance(v, str) and (
            k in allowed or k.startswith("LC_") or (push and k.startswith("XDG_"))
        )
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = "ssh:https:http:git" if push else "none"
    return env


def _git_args(args: list[str]) -> list[str]:
    return [
        "git", "--no-pager",
        "-c", "core.fsmonitor=false",
        "-c", "core.quotepath=false",
        "-c", "core.hooksPath=/dev/null",
        "-c", "submodule.recurse=false",
        "-c", "diff.external=",
        "-c", "protocol.ext.allow=never",
        "-c", "filter.lfs.smudge=",
        "-c", "filter.lfs.clean=",
        "-c", "filter.lfs.process=",
        *args,
    ]


def _clean_reason(raw: str) -> str:
    clean = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", raw or "")
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return "git command failed"
    return clean if len(clean) <= 300 else clean[:299] + "…"


def _utf8_head(data: bytes, limit: int) -> str:
    if len(data) <= limit:
        return data.decode("utf-8", "replace")
    end = limit
    while end > 0 and (data[end] & 0xC0) == 0x80:
        end -= 1
    return data[:end].decode("utf-8", "replace")


def _validate_folder(folder: str | Path, *, allow_group_write: bool = False) -> str:
    try:
        raw = str(folder)
        real = os.path.realpath(raw)
        if not os.path.isdir(real):
            raise ProjectError("project_git_unavailable")
        st = os.lstat(real)
    except OSError:
        raise ProjectError("project_git_unavailable") from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise ProjectError("project_git_unavailable")
    if not allow_group_write and (st.st_mode & 0o022):
        raise ProjectError("project_git_unavailable")
    # Refuse if caller passed a symlinked path that disagrees with realpath
    if os.path.normpath(os.path.abspath(raw)) != real:
        raise ProjectError("project_git_unavailable")
    return real


def _kill_proc_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _run_git_bytes(args: list[str], cwd: str, *, env: dict[str, str] | None = None,
                   push: bool = False, timeout: float = DEFAULT_TIMEOUT,
                   max_bytes: int = MAX_OUTPUT_BYTES) -> tuple[int, bytes, str, bool]:
    """Execute git via direct argv with strict output byte cap and raw stdout bytes."""
    run_env = _git_env(env, push=push)
    try:
        proc = subprocess.Popen(
            _git_args(args),
            cwd=cwd,
            env=run_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
            start_new_session=True,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ProjectError("project_git_unavailable") from None

    out_buf = bytearray()
    err_buf = bytearray()
    truncated = False
    timed_out = False
    sel = selectors.DefaultSelector()
    for stream, buf, cap in ((proc.stdout, out_buf, max_bytes), (proc.stderr, err_buf, MAX_STDERR_BYTES)):
        if stream is not None:
            try:
                os.set_blocking(stream.fileno(), False)
                sel.register(stream, selectors.EVENT_READ, data=(buf, cap))
            except (OSError, ValueError):
                pass

    deadline = time.monotonic() + max(0.5, timeout)
    try:
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                _kill_proc_group(proc)
                break
            events = sel.select(timeout=min(remaining, 0.2))
            for key, _mask in events:
                buf, cap = key.data
                try:
                    chunk = os.read(key.fd, 16384)
                except BlockingIOError:
                    continue
                except OSError:
                    chunk = b""
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                if len(buf) >= cap:
                    truncated = True
                    _kill_proc_group(proc)
                    continue
                room = cap - len(buf)
                if len(chunk) > room:
                    buf.extend(chunk[:room])
                    truncated = True
                    _kill_proc_group(proc)
                else:
                    buf.extend(chunk)
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        _kill_proc_group(proc)
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
    finally:
        sel.close()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    if timed_out:
        raise ProjectError("project_git_failed", "git timed out")
    return (
        proc.returncode if proc.returncode is not None else -1,
        bytes(out_buf),
        _utf8_head(bytes(err_buf), MAX_STDERR_BYTES),
        truncated,
    )


def _run_git(args: list[str], cwd: str, *, env: dict[str, str] | None = None,
             push: bool = False, timeout: float = DEFAULT_TIMEOUT,
             max_bytes: int = MAX_OUTPUT_BYTES) -> tuple[int, str, str, bool]:
    """Execute git via direct argv with strict output byte cap and deadline."""
    code, out_bytes, err, truncated = _run_git_bytes(
        args, cwd, env=env, push=push, timeout=timeout, max_bytes=max_bytes,
    )
    return code, _utf8_head(out_bytes, max_bytes), err, truncated


def _inside_work_tree(repo_path: str) -> bool:
    try:
        code, out, _err, _tr = _run_git(["rev-parse", "--is-inside-work-tree"], repo_path)
        return code == 0 and out.strip() == "true"
    except ProjectError:
        return False


def _ensure_repo_root(repo_path: str) -> str:
    real = _validate_folder(repo_path)
    code, out, _err, _tr = _run_git(["rev-parse", "--show-toplevel"], real)
    if code != 0 or os.path.realpath(out.strip()) != real:
        raise ProjectError("project_git_unavailable")
    return real


def _check_safe_filters(
    repo_root: str,
    *,
    env: dict[str, str] | None = None,
    push: bool = False,
    check_signing: bool = False,
) -> None:
    """Refuse Git inspection, merge, or checkout when unsafe filters, diff/merge/hook drivers, or transport hooks are set."""
    src_env = os.environ if env is None else env
    scan_env = {k: v for k, v in src_env.items() if isinstance(v, str) and not k.startswith("LC_")}
    scan_env["LC_ALL"] = "C"
    scan_env["LANG"] = "C"
    code, out_bytes, err, trunc = _run_git_bytes(
        ["config", "--get-regexp", "--null", "--show-scope", _UNSAFE_CONFIG_GET_PATTERN],
        repo_root,
        env=scan_env,
        push=push,
    )
    if code == 1 and not trunc:
        return
    if code != 0 or trunc:
        raise ProjectError("project_git_failed", _clean_reason(err or "Failed to inspect Git configuration"))
    parts = out_bytes.split(b"\0")
    for idx in range(0, len(parts) - 1, 2):
        scope = parts[idx]
        entry = parts[idx + 1]
        if not entry or scope == b"command":
            continue
        key_b, sep, val_b = entry.partition(b"\n")
        key = key_b.decode("utf-8", "replace")
        val = val_b.decode("utf-8", "replace") if sep else ""
        is_unsafe = (
            bool(_UNSAFE_CONFIG_RE.match(key))
            or (check_signing and scope in (b"local", b"worktree") and bool(_UNSAFE_LOCAL_CONFIG_RE.match(key)))
            or (push and scope in (b"local", b"worktree") and bool(_UNSAFE_PUSH_LOCAL_CONFIG_RE.match(key)))
        )
        if is_unsafe and (not sep or val.strip()):
            raise ProjectError(
                "project_git_unsafe_filters",
                "Repository Git filters or external diff/merge/hook/transport commands cannot run automatically.",
            )


def _branch(repo_path: str) -> str:
    code, out, _err, _tr = _run_git(["symbolic-ref", "--short", "HEAD"], repo_path)
    name = out.strip() if code == 0 else ""
    return name[:240] if name else "HEAD"


def head_sha(folder: str) -> str | None:
    try:
        real = _validate_folder(folder)
        if not _inside_work_tree(real):
            return None
        code, out, _err, _tr = _run_git(["rev-parse", "--verify", "HEAD"], real)
        sha = out.strip()
        return sha if code == 0 and _SHA_RE.fullmatch(sha) else None
    except ProjectError:
        return None


def is_repo(folder: str) -> bool:
    try:
        real = _validate_folder(folder)
    except ProjectError:
        return False
    return _inside_work_tree(real)


def _commit_exists(repo_path: str, sha: str) -> bool:
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        return False
    code, _out, _err, _tr = _run_git(["cat-file", "-e", f"{sha}^{{commit}}"], repo_path)
    return code == 0


def _parse_porcelain_z(raw: str, limit: int = 500) -> list[dict[str, str]]:
    """Parse `git status --porcelain=v1 -z` NUL-delimited records safely."""
    files: list[dict[str, str]] = []
    parts = (raw or "").split("\0")
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        path = entry[3:]
        # In -z mode, renames/copies (R/C in X or Y) emit destination first, then source in the next NUL field.
        if ("R" in status or "C" in status) and i < len(parts):
            i += 1
        if not path:
            continue
        files.append({"status": status.strip() or "?", "path": path})
        if len(files) >= limit:
            break
    return files


def _parse_porcelain(raw: str, limit: int = 500) -> list[dict[str, str]]:
    if "\0" in (raw or ""):
        return _parse_porcelain_z(raw, limit=limit)
    files: list[dict[str, str]] = []
    for line in (raw or "").splitlines():
        if len(line) < 4:
            continue
        status = line[:2]
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[-1]
        if not path:
            continue
        files.append({"status": status.strip() or "?", "path": path})
        if len(files) >= limit:
            break
    return files


def snapshot(folder: str) -> dict:
    """Capture repository base SHA and dirty state before a run."""
    try:
        real = _validate_folder(folder)
        if not _inside_work_tree(real):
            return {"is_repo": False}
        _check_safe_filters(real)
    except ProjectError:
        return {"is_repo": False}
    branch = _branch(real)
    base_sha = head_sha(real)
    code, out, _err, trunc = _run_git(["status", "--porcelain=v1", "--untracked-files=normal", "--", "."], real)
    if code != 0 or trunc:
        return {"is_repo": False}
    dirty = bool(out.strip())
    return {
        "is_repo": True,
        "branch": branch,
        "base_sha": base_sha,
        "base_dirty": dirty,
        "project_path": real,
    }


def status_summary(folder: str) -> dict:
    snap = snapshot(folder)
    if not snap.get("is_repo"):
        return {"is_repo": False, "branch": "", "dirty": False, "changed_files": [], "base_sha": None}
    real = snap["project_path"]
    code, out, _err, s_trunc = _run_git(["status", "--porcelain=v1", "-z", "-uall", "--", "."], real)
    files = _parse_porcelain_z(out) if code == 0 else []
    return {
        "is_repo": True,
        "branch": snap["branch"],
        "dirty": bool(files),
        "changed_files": files,
        "base_sha": snap["base_sha"],
    }


def diff_since(folder: str, base_sha: str | None = None, max_bytes: int = MAX_DIFF_BYTES) -> dict:
    """Return changed files, commits since base_sha, stat summary, and bounded unified diff."""
    try:
        real = _validate_folder(folder)
    except ProjectError:
        return {"is_repo": False, "branch": "", "changed_files": [], "commits_since_base": [],
                "diff": "", "stat": "", "truncated": False}
    if not _inside_work_tree(real):
        return {"is_repo": False, "branch": "", "changed_files": [], "commits_since_base": [],
                "diff": "", "stat": "", "truncated": False, "status_failed": False, "status_truncated": False}
    _check_safe_filters(real)
    branch = _branch(real)
    head = head_sha(real)
    code, out, _err, s_trunc = _run_git(["status", "--porcelain=v1", "-z", "-uall", "--", "."], real)
    files = _parse_porcelain_z(out) if code == 0 else []
    valid_base = base_sha if isinstance(base_sha, str) and _commit_exists(real, base_sha) else None
    target = valid_base or head
    diff_ref = [target] if target else ["--cached"]
    d_code, diff_out, _d_err, d_trunc = _run_git(
        ["diff", "--no-ext-diff", "--no-textconv", "--no-color", *diff_ref, "--"],
        real,
        max_bytes=max_bytes,
    )
    if d_code != 0 and not diff_out:
        diff_out = ""
    _s_code, stat_out, _s_err, _s_trunc = _run_git(
        ["diff", "--no-ext-diff", "--no-textconv", "--no-color", "--stat", *diff_ref, "--"],
        real,
        max_bytes=64 * 1024,
    )
    commits: list[dict[str, str]] = []
    if valid_base:
        l_code, l_out, _l_err, _l_trunc = _run_git(
            ["log", "--no-show-signature", "--format=%H%x09%s", "-n", "20", f"{valid_base}..HEAD"],
            real,
        )
        if l_code == 0:
            for line in l_out.splitlines():
                if "\t" not in line:
                    continue
                sha, subject = line.split("\t", 1)
                commits.append({"sha": sha, "subject": subject})
    r_code, r_out, _r_err, _rt = _run_git(["remote"], real)
    has_remote = r_code == 0 and bool(r_out.strip())
    ahead = 0
    if head:
        a_code, a_out, _a_err, _at = _run_git(["rev-list", "--count", "@{u}..HEAD"], real)
        if a_code == 0:
            try:
                ahead = max(0, int(a_out.strip()))
            except ValueError:
                ahead = 0
    return {
        "is_repo": True,
        "branch": branch,
        "base_sha": valid_base,
        "head_sha": head,
        "changed_files": files,
        "commits_since_base": commits,
        "has_remote": has_remote,
        "ahead": ahead,
        "stat": stat_out,
        "diff": diff_out,
        "truncated": d_trunc or s_trunc,
        "status_truncated": s_trunc,
        "status_failed": code != 0,
    }


def commit_all(folder: str, message: str) -> dict:
    """Stage working-tree changes and commit with `message`."""
    trimmed = (message or "").strip() if isinstance(message, str) else ""
    if not trimmed or "\0" in trimmed or len(trimmed.encode("utf-8", "replace")) > 2000:
        raise ProjectError("invalid", "Invalid commit message")
    real = _ensure_repo_root(folder)
    _check_safe_filters(real, check_signing=True)
    code, _out, err, _tr = _run_git(["add", "-A", "--", "."], real)
    if code != 0:
        raise ProjectError("project_git_failed", _clean_reason(err))
    c_code, _co, _ce, _ctr = _run_git(["diff", "--cached", "--quiet"], real)
    if c_code == 0:
        raise ProjectError("project_git_empty")
    m_code, m_out, m_err, _mtr = _run_git(["commit", "-m", trimmed], real, timeout=30.0)
    if m_code != 0:
        raise ProjectError("project_git_failed", _clean_reason(m_err or m_out))
    return {"commit": head_sha(real), "output": _clean_reason(m_out or m_err)}


def _read_single_config(repo_root: str, key: str, *, env: dict[str, str] | None = None,
                        push: bool = False, bool_type: bool = False) -> str | None:
    args = ["config", "--get"]
    if bool_type:
        args.append("--bool")
    args.extend(["--null", key])
    code, out, err, trunc = _run_git(args, repo_root, env=env, push=push)
    if code == 1 and not trunc:
        return None
    if code != 0 or trunc:
        raise ProjectError("project_git_failed", _clean_reason(err or f"Failed to read {key}"))
    val = out.rstrip("\0").strip()
    return val or None


def _read_all_config(repo_root: str, key: str, *, env: dict[str, str] | None = None,
                     push: bool = False) -> list[str]:
    code, out, err, trunc = _run_git(["config", "--get-all", "--null", key], repo_root, env=env, push=push)
    if code == 1 and not trunc:
        return []
    if code != 0 or trunc:
        raise ProjectError("project_git_failed", _clean_reason(err or f"Failed to read {key}"))
    return [part.strip() for part in out.split("\0") if part.strip()]


def _resolve_push_target(repo_root: str, env: dict[str, str] | None = None) -> tuple[str, str, str]:
    branch = _full_branch_name(repo_root)
    if not branch or _WORKTREE_BRANCH_RE.fullmatch(branch):
        raise ProjectError("project_git_failed", "Switch to a normal branch before pushing.")
    push_mode = (_read_single_config(repo_root, "push.default", env=env, push=True) or "simple").lower()
    if push_mode == "nothing":
        raise ProjectError("project_git_failed", "push.default is set to nothing.")
    if push_mode not in ("simple", "upstream", "tracking", "current"):
        raise ProjectError("project_git_failed", f"push.default={push_mode} is not supported automatically.")
    push_remote = _read_single_config(repo_root, f"branch.{branch}.pushRemote", env=env, push=True)
    push_default = _read_single_config(repo_root, "remote.pushDefault", env=env, push=True)
    track_remote = _read_single_config(repo_root, f"branch.{branch}.remote", env=env, push=True)
    remote = push_remote or push_default or track_remote
    if not remote:
        r_code, r_out, r_err, r_tr = _run_git(["remote"], repo_root, env=env, push=True)
        if r_code != 0 or r_tr:
            raise ProjectError("project_git_failed", _clean_reason(r_err or "Failed to list Git remotes"))
        remotes = [line.strip() for line in r_out.splitlines() if line.strip()]
        if "origin" in remotes:
            remote = "origin"
        elif len(remotes) == 1:
            remote = remotes[0]
    if not remote or remote.startswith("-"):
        raise ProjectError("project_git_failed", "No configured Git remote for branch.")
    if _read_single_config(repo_root, f"remote.{remote}.mirror", env=env, push=True, bool_type=True) == "true":
        raise ProjectError("project_git_failed", "Mirror remotes cannot be pushed automatically.")
    rp_code, rp_out, rp_err, rp_tr = _run_git(
        ["config", "--get-all", "--null", f"remote.{remote}.push"],
        repo_root,
        env=env,
        push=True,
    )
    if (rp_code == 0 and any(p.strip() for p in rp_out.split("\0"))) or rp_code not in (0, 1) or rp_tr:
        if rp_code not in (0, 1) or rp_tr:
            raise ProjectError("project_git_failed", _clean_reason(rp_err or "Failed to read remote push refspecs"))
        raise ProjectError("project_git_failed", "Custom remote push refspecs are not supported automatically.")
    target_ref = f"refs/heads/{branch}"
    merge_refs = _read_all_config(repo_root, f"branch.{branch}.merge", env=env, push=True)
    if len(merge_refs) > 1:
        raise ProjectError("project_git_failed", "Multiple upstream merge refs are not supported automatically.")
    merge_ref = merge_refs[0] if merge_refs else None
    auto_setup = _read_single_config(repo_root, "push.autoSetupRemote", env=env, push=True, bool_type=True) == "true"
    if push_mode in ("upstream", "tracking"):
        if track_remote != remote:
            raise ProjectError(
                "project_git_failed",
                "Configured push remote does not match upstream remote under push.default=upstream.",
            )
        if not merge_ref or not merge_ref.startswith("refs/heads/") or _WORKTREE_BRANCH_RE.fullmatch(merge_ref[len("refs/heads/"):]):
            raise ProjectError("project_git_failed", "Branch has no valid upstream branch under push.default=upstream.")
        target_ref = merge_ref
    elif push_mode == "simple":
        if track_remote == remote and merge_ref:
            if not merge_ref.startswith("refs/heads/") or _WORKTREE_BRANCH_RE.fullmatch(merge_ref[len("refs/heads/"):]):
                raise ProjectError("project_git_failed", "Branch has no valid upstream branch under push.default.")
            if merge_ref != f"refs/heads/{branch}":
                raise ProjectError(
                    "project_git_failed",
                    "Upstream branch name does not match local branch under push.default.",
                )
        elif not auto_setup:
            raise ProjectError(
                "project_git_failed",
                "Branch has no configured upstream for remote under push.default=simple.",
            )
    return remote, branch, target_ref


def push(folder: str, environment: dict | None = None) -> dict:
    """Push current branch commits to configured remote without publishing stray worktree refs."""
    real = _validate_folder(folder)
    if not _inside_work_tree(real):
        raise ProjectError("project_git_unavailable")
    _check_safe_filters(real, env=environment, push=True, check_signing=True)
    remote, branch, target_ref = _resolve_push_target(real, env=environment)
    code, out, err, _tr = _run_git(
        [
            "-c", "protocol.ext.allow=never",
            "-c", f"remote.{remote}.mirror=false",
            "push",
            "--no-follow-tags",
            "--recurse-submodules=no",
            "--",
            remote,
            f"refs/heads/{branch}:{target_ref}",
        ],
        real,
        env=environment,
        push=True,
        timeout=60.0,
    )
    if code != 0:
        raise ProjectError("project_git_failed", _clean_reason(err or out))
    return {"output": _clean_reason(err or out)}


def discard_changes(folder: str, base_sha: str | None = None, *, base_dirty: bool = False) -> dict:
    """Reset working-tree edits back to HEAD without moving commits or erasing pre-run edits."""
    real = _ensure_repo_root(folder)
    _check_safe_filters(real)
    if base_dirty:
        raise ProjectError(
            "project_git_discard_dirty_base",
            "Cannot automatically discard because the repository already had uncommitted edits before the run.",
        )
    current_head = head_sha(real)
    if not current_head:
        raise ProjectError("project_git_unavailable")
    if base_sha is not None:
        if not isinstance(base_sha, str) or not _commit_exists(real, base_sha) or current_head != base_sha:
            raise ProjectError(
                "project_git_discard_head_moved",
                "HEAD changed after the run started; review commits and reset manually if intended.",
            )
    r_code, _ro, r_err, _rt = _run_git(["reset", "--hard", "HEAD"], real, timeout=30.0)
    if r_code != 0:
        raise ProjectError("project_git_failed", _clean_reason(r_err))
    c_code, _co, c_err, _ct = _run_git(["clean", "-fd"], real, timeout=30.0)
    if c_code != 0:
        raise ProjectError("project_git_failed", _clean_reason(c_err))
    return {"discarded": True, "head": current_head}


def worktrees_root(data_dir: Path) -> Path:
    """Return validated private `data_dir / 'worktrees'` directory (`0700`, non-symlink)."""
    base = Path(data_dir)
    base.mkdir(parents=True, exist_ok=True)
    base_real = os.path.realpath(base)
    root = Path(base_real) / "worktrees"
    try:
        os.mkdir(root, mode=0o700)
    except FileExistsError:
        pass
    except OSError:
        raise ProjectError("project_store_unavailable") from None
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(root), flags)
    except OSError:
        raise ProjectError("project_store_unavailable") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise ProjectError("project_store_unavailable")
        os.fchmod(fd, 0o700)
        st2 = os.fstat(fd)
        if st2.st_mode & 0o077:
            raise ProjectError("project_store_unavailable")
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return root


def _ensure_within_worktrees(root: Path, candidate: str | Path) -> Path:
    if os.path.islink(candidate):
        raise ProjectError("project_git_unavailable")
    root_real = os.path.realpath(root)
    cand_norm = os.path.normpath(os.path.abspath(str(candidate)))
    if os.path.dirname(cand_norm) != root_real:
        raise ProjectError("project_git_unavailable")
    cand_real = os.path.realpath(cand_norm)
    if cand_real != cand_norm:
        raise ProjectError("project_git_unavailable")
    try:
        if os.path.commonpath([root_real, cand_real]) != root_real or cand_real == root_real:
            raise ProjectError("project_git_unavailable")
    except ValueError:
        raise ProjectError("project_git_unavailable") from None
    return Path(cand_real)


def create_worktree(repo_folder: str, data_dir: Path, project_id: str, run_id: str) -> dict:
    """Create an isolated per-run Git worktree and temporary branch."""
    if not isinstance(project_id, str) or not isinstance(run_id, str) \
            or not _SHORT_HEX_RE.fullmatch(project_id[:16]) or not _SHORT_HEX_RE.fullmatch(run_id[:16]):
        raise ProjectError("invalid", "Invalid worktree identifier")
    branch_name = f"maprisma/{project_id[:8]}-{run_id[:8]}"
    if not _WORKTREE_BRANCH_RE.fullmatch(branch_name):
        raise ProjectError("invalid", "Invalid worktree branch")
    repo_root = _ensure_repo_root(repo_folder)
    _check_safe_filters(repo_root)
    base_sha = head_sha(repo_root)
    if not base_sha:
        raise ProjectError("project_git_unavailable")
    base_branch = _branch(repo_root)
    wt_root = worktrees_root(data_dir)
    wt_dir = wt_root / f"{project_id[:8]}-{run_id[:8]}"
    if wt_dir.exists() or os.path.islink(wt_dir):
        remove_worktree(repo_root, str(wt_dir), data_dir, branch_name)
    code, out, err, _tr = _run_git(
        ["worktree", "add", "--no-checkout", "-b", branch_name, str(wt_dir), "HEAD"],
        repo_root,
        timeout=30.0,
    )
    if code != 0:
        raise ProjectError("project_git_failed", _clean_reason(err or out))
    wt_real = _ensure_within_worktrees(wt_root, wt_dir)
    try:
        if _ensure_repo_root(str(wt_real)) != str(wt_real):
            raise ProjectError("project_git_unavailable")
        _check_safe_filters(str(wt_real))
        rs_code, rs_out, rs_err, _rs_tr = _run_git(
            ["--work-tree", str(wt_real), "reset", "--hard", "HEAD"],
            str(wt_real),
            timeout=30.0,
        )
        if rs_code != 0:
            raise ProjectError("project_git_failed", _clean_reason(rs_err or rs_out))
    except ProjectError:
        remove_worktree(repo_root, str(wt_real), data_dir, branch_name)
        raise
    return {
        "path": str(wt_real),
        "branch": branch_name,
        "base_sha": base_sha,
        "base_branch": base_branch,
        "repo_root": repo_root,
    }


def _lookup_worktree_registration(
    repo_real: str,
    wt_path: str,
    *,
    expected_branch: str | None = None,
) -> bool | None:
    wt_real = os.path.realpath(wt_path)
    code, out, _err, trunc = _run_git(["worktree", "list", "--porcelain", "-z"], repo_real)
    if code != 0 or trunc:
        return None
    cur_path: str | None = None
    cur_branch: str | None = None
    matched = False

    def flush() -> None:
        nonlocal cur_path, cur_branch, matched
        if cur_path is not None and os.path.realpath(cur_path) == wt_real:
            if expected_branch is None or cur_branch == f"refs/heads/{expected_branch}":
                matched = True
        cur_path = None
        cur_branch = None

    for tok in out.split("\0"):
        if not tok:
            flush()
        elif tok.startswith("worktree "):
            cur_path = tok[len("worktree "):]
        elif tok.startswith("branch "):
            cur_branch = tok[len("branch "):]
    flush()
    return matched


def _verify_admin_against_root(wt_path: Path, wt_admin_unres: Path,
                               expected_branch: str | None = None) -> Path | None:
    """Verify <wt>/.git and <wt_admin_unres>/<name>/gitdir (plus optional HEAD) without symlinks."""
    try:
        st_dir = os.lstat(wt_path)
        if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode) or st_dir.st_uid != os.getuid():
            return None
        wt_dotgit = wt_path / ".git"
        st_dg = os.lstat(wt_dotgit)
        if stat.S_ISLNK(st_dg.st_mode) or not stat.S_ISREG(st_dg.st_mode) or st_dg.st_uid != os.getuid() or st_dg.st_size > 4096:
            return None
        first_line = wt_dotgit.read_text("utf-8", "strict").splitlines()[0].strip()
        if not first_line.lower().startswith("gitdir:"):
            return None
        raw_target = first_line[len("gitdir:"):].strip()
        if not raw_target:
            return None
        admin_cand = Path(raw_target) if os.path.isabs(raw_target) else (wt_path / raw_target)
        if os.path.islink(admin_cand):
            return None
        admin_real = Path(os.path.realpath(admin_cand))
        if admin_real != Path(os.path.normpath(os.path.abspath(str(admin_cand)))):
            return None
        st_adm = os.lstat(admin_real)
        if stat.S_ISLNK(st_adm.st_mode) or not stat.S_ISDIR(st_adm.st_mode) or st_adm.st_uid != os.getuid():
            return None

        if os.path.islink(wt_admin_unres):
            return None
        st_root = os.lstat(wt_admin_unres)
        if stat.S_ISLNK(st_root.st_mode) or not stat.S_ISDIR(st_root.st_mode) or st_root.st_uid != os.getuid():
            return None
        wt_admin_root = Path(os.path.realpath(wt_admin_unres))
        if wt_admin_root != Path(os.path.normpath(os.path.abspath(str(wt_admin_unres)))):
            return None
        if os.path.commonpath([str(wt_admin_root), str(admin_real)]) != str(wt_admin_root) or admin_real.parent != wt_admin_root:
            return None
        if os.path.lexists(admin_real / "locked"):
            return None

        back_file = admin_real / "gitdir"
        st_bk = os.lstat(back_file)
        if stat.S_ISLNK(st_bk.st_mode) or not stat.S_ISREG(st_bk.st_mode) or st_bk.st_uid != os.getuid() or st_bk.st_size > 4096:
            return None
        back_raw = back_file.read_text("utf-8", "strict").splitlines()[0].strip()
        back_path = Path(back_raw) if os.path.isabs(back_raw) else (admin_real / back_raw)
        if os.path.realpath(back_path) != os.path.realpath(wt_dotgit):
            return None

        if expected_branch is not None:
            head_file = admin_real / "HEAD"
            st_hd = os.lstat(head_file)
            if stat.S_ISLNK(st_hd.st_mode) or not stat.S_ISREG(st_hd.st_mode) or st_hd.st_uid != os.getuid() or st_hd.st_size > 4096:
                return None
            head_line = head_file.read_text("utf-8", "strict").splitlines()[0].strip()
            if head_line != f"ref: refs/heads/{expected_branch}":
                return None
        return admin_real
    except (OSError, UnicodeError, IndexError, ValueError, ProjectError):
        return None


def _verified_admin_dir(repo_real: str, wt_path: Path, expected_branch: str | None = None) -> Path | None:
    """Return linked worktree admin dir using Git common dir (requires safe repo config)."""
    try:
        c_code, c_out, _ce, c_tr = _run_git(["rev-parse", "--git-common-dir"], repo_real)
        if c_code != 0 or c_tr or not c_out.strip():
            return None
        common_raw = c_out.strip()
        common_dir = Path(os.path.realpath(common_raw if os.path.isabs(common_raw) else os.path.join(repo_real, common_raw)))
        return _verify_admin_against_root(wt_path, common_dir / "worktrees", expected_branch=expected_branch)
    except (OSError, ValueError, ProjectError):
        return None


def _verified_admin_dir_fs(repo_real: str, wt_path: Path, expected_branch: str | None = None) -> Path | None:
    """Verify linked worktree admin dir directly on disk without invoking git."""
    try:
        dot_git = Path(repo_real) / ".git"
        st_git = os.lstat(dot_git)
        if stat.S_ISLNK(st_git.st_mode) or not stat.S_ISDIR(st_git.st_mode) or st_git.st_uid != os.getuid():
            return None
        return _verify_admin_against_root(wt_path, dot_git / "worktrees", expected_branch=expected_branch)
    except (OSError, ValueError):
        return None


def _worktree_locked_or_unverifiable_fs(wt_path: Path) -> bool:
    """Return True if a linked checkout has a lock marker or a missing/unverifiable .git pointer."""
    wt_dotgit = wt_path / ".git"
    if not os.path.lexists(wt_dotgit):
        return True
    try:
        st_dg = os.lstat(wt_dotgit)
        if stat.S_ISLNK(st_dg.st_mode) or not stat.S_ISREG(st_dg.st_mode) or st_dg.st_size > 4096:
            return True
        first_line = wt_dotgit.read_text("utf-8", "strict").splitlines()[0].strip()
        if not first_line.lower().startswith("gitdir:"):
            return True
        raw_target = first_line[len("gitdir:"):].strip()
        if not raw_target:
            return True
        admin_cand = Path(raw_target) if os.path.isabs(raw_target) else (wt_path / raw_target)
        if os.path.islink(admin_cand) or not admin_cand.is_dir():
            return True
        return os.path.lexists(admin_cand / "locked")
    except (OSError, UnicodeError, IndexError):
        return True


def _rmtree_confined_dir(target: Path | None) -> None:
    if target is not None and not os.path.islink(target) and target.exists():
        try:
            st_after = os.lstat(target)
            if not stat.S_ISLNK(st_after.st_mode) and stat.S_ISDIR(st_after.st_mode) and st_after.st_uid == os.getuid():
                shutil.rmtree(target)
        except OSError:
            pass


def remove_worktree(repo_folder: str, worktree_path: str, data_dir: Path,
                    branch: str | None = None, *, strict: bool = False) -> None:
    """Remove isolated worktree directory and branch (strictly confined under worktrees_root)."""
    wt_target: Path | None = None
    wt_exists = False
    try:
        wt_root = worktrees_root(data_dir)
        wt_target = _ensure_within_worktrees(wt_root, worktree_path)
        wt_exists = os.path.lexists(wt_target)
        if wt_exists:
            st = os.lstat(wt_target)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                if strict:
                    raise ProjectError("project_git_unavailable")
                wt_target = None
    except ProjectError:
        if strict:
            raise
        wt_target = None
    except OSError:
        if strict:
            raise ProjectError("project_git_unavailable") from None
        wt_target = None

    repo_real: str | None = None
    in_tree = False
    repo_safe = False
    wt_safe = False
    try:
        repo_real = _validate_folder(repo_folder)
        in_tree = _inside_work_tree(repo_real)
        if in_tree:
            _check_safe_filters(repo_real)
        repo_safe = True
    except ProjectError:
        if strict:
            raise
        repo_safe = False

    if strict and (not in_tree or repo_real is None):
        raise ProjectError("project_git_unavailable")

    if repo_safe and wt_target is not None and not os.path.islink(wt_target) and wt_target.exists():
        try:
            if _inside_work_tree(str(wt_target)):
                _check_safe_filters(str(wt_target))
            wt_safe = True
        except ProjectError:
            if strict:
                raise
            wt_safe = False

    if strict:
        assert repo_real is not None and wt_target is not None
        reg_any = _lookup_worktree_registration(repo_real, str(wt_target))
        if reg_any is None:
            raise ProjectError("project_git_failed", "Failed to inspect registered worktrees.")
        reg_branch = (
            _lookup_worktree_registration(repo_real, str(wt_target), expected_branch=branch)
            if branch else reg_any
        )
        if reg_branch is None:
            raise ProjectError("project_git_failed", "Failed to inspect registered worktrees.")
        if reg_any and branch and not reg_branch:
            raise ProjectError("project_git_branch_changed")
        if not reg_any and wt_exists:
            raise ProjectError("project_git_unavailable")
        if reg_any:
            r_code, r_out, r_err, _r_tr = _run_git(
                ["worktree", "remove", "--force", str(wt_target)],
                repo_real,
                timeout=15.0,
            )
            if r_code != 0:
                raise ProjectError("project_git_failed", _clean_reason(r_err or r_out))
        if branch and _WORKTREE_BRANCH_RE.fullmatch(branch):
            s_code, _so, s_err, _st = _run_git(
                ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                repo_real,
            )
            if s_code == 0:
                b_code, b_out, b_err, _b_tr = _run_git(["branch", "-D", branch], repo_real, timeout=10.0)
                if b_code != 0:
                    raise ProjectError("project_git_failed", _clean_reason(b_err or b_out))
            elif s_code != 1:
                raise ProjectError("project_git_failed", _clean_reason(s_err))
        return

    removed_ok = False
    if repo_safe and in_tree and repo_real is not None and wt_target is not None:
        try:
            if not wt_exists:
                reg = _lookup_worktree_registration(repo_real, str(wt_target), expected_branch=branch)
                if reg is True:
                    r_code, _ro, _re, _rt = _run_git(
                        ["worktree", "remove", "--force", str(wt_target)],
                        repo_real,
                        timeout=15.0,
                    )
                    removed_ok = r_code == 0
                elif reg is False:
                    removed_ok = True
            elif wt_safe:
                r_code, _ro, _re, _rt = _run_git(
                    ["worktree", "remove", "--force", str(wt_target)],
                    repo_real,
                    timeout=15.0,
                )
                removed_ok = r_code == 0 or not os.path.lexists(wt_target)
            else:
                admin_dir = _verified_admin_dir(repo_real, wt_target, expected_branch=branch)
                if admin_dir is not None:
                    _rmtree_confined_dir(wt_target)
                    if not os.path.lexists(wt_target):
                        removed_ok = True
                        _rmtree_confined_dir(admin_dir)
        except ProjectError:
            removed_ok = False
    elif not repo_safe and repo_real is not None and wt_target is not None:
        admin_dir = _verified_admin_dir_fs(repo_real, wt_target, expected_branch=branch)
        if admin_dir is not None:
            _rmtree_confined_dir(wt_target)
            if not os.path.lexists(wt_target):
                _rmtree_confined_dir(admin_dir)
    if wt_safe and repo_safe:
        # Never force-delete checkout if git worktree remove refused (e.g., locked worktree).
        pass
    elif repo_safe and not removed_ok and not in_tree and wt_target is not None:
        if not _worktree_locked_or_unverifiable_fs(wt_target):
            _rmtree_confined_dir(wt_target)
    if removed_ok and branch and _WORKTREE_BRANCH_RE.fullmatch(branch) and repo_safe and in_tree and repo_real is not None:
        try:
            _run_git(["branch", "-D", branch], repo_real, timeout=10.0)
        except ProjectError:
            pass


def merge_worktree(repo_folder: str, worktree_path: str, branch: str, data_dir: Path,
                   commit_message: str | None = None, expected_base_branch: str | None = None) -> dict:
    """Commit any uncommitted worktree changes, merge `branch` into base repo, and clean up worktree."""
    if not isinstance(branch, str) or not _WORKTREE_BRANCH_RE.fullmatch(branch):
        raise ProjectError("invalid", "Invalid worktree branch")
    repo_root = _ensure_repo_root(repo_folder)
    _check_safe_filters(repo_root, check_signing=True)
    wt_root = worktrees_root(data_dir)
    wt_real = _ensure_within_worktrees(wt_root, worktree_path)
    if not _inside_work_tree(str(wt_real)):
        raise ProjectError("project_git_unavailable")
    _check_safe_filters(str(wt_real), check_signing=True)
    if expected_base_branch and _branch(repo_root) != expected_base_branch:
        raise ProjectError("project_git_branch_changed")
    if _branch(str(wt_real)) != branch:
        raise ProjectError("project_git_branch_changed")
    b_code, b_out, b_err, b_trunc = _run_git(
        ["status", "--porcelain=v1", "--untracked-files=normal", "--", "."],
        repo_root,
    )
    if b_code != 0 or b_trunc or b_out.strip():
        if b_code != 0 or b_trunc:
            raise ProjectError("project_git_failed", _clean_reason(b_err or "Base status check failed"))
        raise ProjectError("project_git_dirty_base")
    w_code, w_out, w_err, w_trunc = _run_git(
        ["status", "--porcelain=v1", "-uall", "--", "."],
        str(wt_real),
    )
    if w_code != 0 or w_trunc:
        raise ProjectError(
            "project_git_failed",
            _clean_reason(w_err or "Worktree status output was truncated or failed; aborting merge."),
        )
    if w_out.strip():
        msg = (commit_message or "").strip() or "Apply AI Agents Map project changes"
        _commit_wt(str(wt_real), msg)
    a_code, a_out, _ae, _at = _run_git(["rev-list", "--count", f"HEAD..{branch}"], repo_root)
    try:
        ahead = int(a_out.strip()) if a_code == 0 else 0
    except ValueError:
        ahead = 0
    if ahead <= 0:
        raise ProjectError("project_git_empty")
    merge_x_flags, merge_flags, clear_cfg = _merge_strategy_options(repo_root)
    _check_untracked_merge_collisions(repo_root, branch, merge_x_flags, clear_cfg)
    m_code, m_out, m_err, _mt = _run_git(
        [
            *clear_cfg,
            "merge",
            "--no-edit",
            "--no-overwrite-ignore",
            "--strategy=ort",
            *merge_flags,
            *merge_x_flags,
            branch,
        ],
        repo_root,
        timeout=30.0,
    )
    if m_code != 0:
        try:
            _run_git(["merge", "--abort"], repo_root)
        except ProjectError:
            pass
        raise ProjectError("project_git_conflict", _clean_reason(m_err or m_out))
    remove_worktree(repo_root, str(wt_real), data_dir, branch)
    b_left, _bo, _be, _bt = _run_git(["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], repo_root)
    cleaned = not wt_real.exists() and b_left == 1
    return {"commit": head_sha(repo_root), "merged": True, "worktree_cleaned": cleaned}


_SAFE_ORT_X_OPTS = frozenset({
    "ours", "theirs", "patience", "ignore-space-change", "ignore-all-space",
    "ignore-space-at-eol", "ignore-cr-at-eol", "renormalize", "no-renormalize",
})
_SAFE_MERGE_FLAGS = frozenset({"--ff", "--no-ff", "--ff-only"})


def _full_branch_name(repo_root: str) -> str | None:
    s_code, s_out, s_err, s_trunc = _run_git_bytes(["symbolic-ref", "-q", "HEAD"], repo_root)
    if s_code == 1 and not s_trunc:
        return None
    if s_code != 0 or s_trunc:
        raise ProjectError("project_git_failed", _clean_reason(s_err or "Failed to inspect HEAD ref"))
    ref_bytes = s_out[:-1] if s_out.endswith(b"\n") else s_out
    prefix = b"refs/heads/"
    if not ref_bytes.startswith(prefix):
        return None
    return os.fsdecode(ref_bytes[len(prefix):])


def _merge_strategy_options(repo_root: str) -> tuple[list[str], list[str], list[str]]:
    base = _full_branch_name(repo_root)
    if not base:
        return [], [], []
    cfg_key = f"branch.{base}.mergeOptions"
    c_code, c_out, c_err, c_trunc = _run_git(["config", "--get", "--null", cfg_key], repo_root)
    if c_code == 1:
        return [], [], []
    if c_code != 0 or c_trunc:
        raise ProjectError("project_git_failed", _clean_reason(c_err or "Failed to read mergeOptions"))
    line = c_out.rstrip("\0").strip()
    if not line:
        return [], [], ["-c", f"{cfg_key}="]
    try:
        words = shlex.split(line)
    except ValueError:
        raise ProjectError("project_git_failed", "Unsupported branch mergeOptions") from None
    x_tokens: list[str] = []
    m_tokens: list[str] = []
    i = 0
    while i < len(words):
        tok = words[i]
        if tok in _SAFE_MERGE_FLAGS:
            m_tokens.append(tok)
            i += 1
            continue
        if tok == "-X" and i + 1 < len(words):
            opt = words[i + 1]
            i += 2
        elif tok.startswith("-X"):
            opt = tok[2:]
            i += 1
        else:
            raise ProjectError("project_git_failed", f"Unsupported branch mergeOptions: {tok}")
        if opt not in _SAFE_ORT_X_OPTS:
            raise ProjectError("project_git_failed", f"Unsupported merge strategy option: {opt}")
        x_tokens.append(f"-X{opt}")
    return x_tokens, m_tokens, ["-c", f"{cfg_key}="]


def _check_untracked_merge_collisions(
    repo_root: str,
    branch: str,
    x_flags: list[str] | None = None,
    clear_cfg: list[str] | None = None,
) -> None:
    mt_code, mt_out, mt_err, mt_trunc = _run_git_bytes(
        [*(clear_cfg or []), "merge-tree", "--write-tree", "--name-only", "-z", *(x_flags or []), "HEAD", branch],
        repo_root,
    )
    if mt_trunc or mt_code not in (0, 1):
        raise ProjectError("project_git_failed", _clean_reason(mt_err or "Failed to compute merge tree"))
    if mt_code == 1:
        raise ProjectError("project_git_conflict", _clean_reason(mt_err or "Merge conflict"))
    merge_tree = mt_out.split(b"\0", 1)[0].decode("ascii", "strict")
    if not _SHA_RE.match(merge_tree):
        raise ProjectError("project_git_failed", "Invalid merge-tree result")

    d_code, d_out, d_err, d_trunc = _run_git_bytes(
        ["diff-tree", "-r", "-z", "--no-commit-id", "--diff-filter=ACMRT", "--name-only", "HEAD", merge_tree],
        repo_root,
    )
    if d_code != 0 or d_trunc:
        raise ProjectError("project_git_failed", _clean_reason(d_err or "Failed to inspect incoming merge paths"))
    incoming = [entry for entry in d_out.split(b"\0") if entry]
    if not incoming:
        return

    query_specs: list[bytes] = []
    seen_specs: set[bytes] = set()
    for rel in incoming:
        parts = rel.split(b"/")
        if rel.startswith(b"/") or any(seg in (b"", b".", b"..") for seg in parts):
            raise ProjectError("project_git_conflict", f"Unsafe incoming merge path: {os.fsdecode(rel)}")
        if rel not in seen_specs:
            seen_specs.add(rel)
            query_specs.append(b":(literal)" + rel)
        cur = Path(repo_root)
        anc_bytes = b""
        for seg in parts[:-1]:
            cur = cur / os.fsdecode(seg)
            anc_bytes = seg if not anc_bytes else (anc_bytes + b"/" + seg)
            # Only check an ancestor when it exists on disk as a file or symlink (a directory holds siblings).
            if os.path.lexists(cur) and (os.path.islink(cur) or not os.path.isdir(cur)):
                if anc_bytes not in seen_specs:
                    seen_specs.add(anc_bytes)
                    query_specs.append(b":(literal)" + anc_bytes)

    batch_size = 100
    for start in range(0, len(query_specs), batch_size):
        batch = [os.fsdecode(s) for s in query_specs[start:start + batch_size]]
        for base_args in (
            ["ls-files", "-z", "--others", "--exclude-standard", "--"],
            ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--"],
        ):
            o_code, o_out, o_err, o_trunc = _run_git_bytes([*base_args, *batch], repo_root)
            if o_code != 0:
                raise ProjectError("project_git_failed", _clean_reason(o_err or "Failed to inspect local ignored paths"))
            if o_trunc:
                raise ProjectError("project_git_conflict", "Merge would overwrite local ignored or untracked files")
            for entry in o_out.split(b"\0"):
                if entry:
                    raise ProjectError(
                        "project_git_conflict",
                        f"Merge would overwrite local ignored or untracked path: {os.fsdecode(entry)}",
                    )


def _commit_wt(worktree_path: str, message: str) -> None:
    if not message or "\0" in message or len(message.encode("utf-8", "replace")) > 2000:
        raise ProjectError("invalid", "Invalid commit message")
    code, _o, err, _t = _run_git(["add", "-A", "--", "."], worktree_path)
    if code != 0:
        raise ProjectError("project_git_failed", _clean_reason(err))
    c_code, _co, _ce, _ct = _run_git(["diff", "--cached", "--quiet"], worktree_path)
    if c_code != 0:
        m_code, m_out, m_err, _mt = _run_git(["commit", "-m", message], worktree_path, timeout=30.0)
        if m_code != 0:
            raise ProjectError("project_git_failed", _clean_reason(m_err or m_out))


def is_finite_positive_budget(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value) and 0 < float(value) <= 1000.0
