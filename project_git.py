"""Safe, shell-free Git inspection, diff/commit/push/discard, and isolated per-run worktrees."""

from __future__ import annotations

import math
import os
import re
import selectors
import shlex
import shutil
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
    return env


def _git_args(args: list[str]) -> list[str]:
    return [
        "git", "--no-pager",
        "-c", "core.fsmonitor=false",
        "-c", "core.quotepath=false",
        "-c", "core.hooksPath=/dev/null",
        "-c", "submodule.recurse=false",
        "-c", "diff.external=",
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
                proc.kill()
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
                    proc.kill()
                    continue
                room = cap - len(buf)
                if len(chunk) > room:
                    buf.extend(chunk[:room])
                    truncated = True
                    proc.kill()
                else:
                    buf.extend(chunk)
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        proc.kill()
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


def _check_safe_filters(repo_root: str) -> None:
    """Refuse Git inspection or checkout when repo/user/local filters, diff commands, or transport hooks are set."""
    code, out, err, _tr = _run_git(
        ["config", "--get-regexp", r"^(filter\..*\.(smudge|clean|process)|diff\..*\.(command|textconv)|core\.(gitProxy|sshCommand|askPass))$"],
        repo_root,
    )
    if code == 1:
        return
    if code != 0:
        raise ProjectError("project_git_failed", _clean_reason(err))
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[1].strip():
            raise ProjectError(
                "project_git_unsafe_filters",
                "Repository Git filters or external diff/transport commands cannot run automatically.",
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


def _parse_porcelain(raw: str, limit: int = 500) -> list[dict[str, str]]:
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
    code, out, _err, s_trunc = _run_git(["status", "--porcelain=v1", "-uall", "--", "."], real)
    files = _parse_porcelain(out) if code == 0 else []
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
    code, out, _err, s_trunc = _run_git(["status", "--porcelain=v1", "-uall", "--", "."], real)
    files = _parse_porcelain(out) if code == 0 else []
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
            ["log", "--format=%H%x09%s", "-n", "20", f"{valid_base}..HEAD"],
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
    _check_safe_filters(real)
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


def push(folder: str, environment: dict | None = None) -> dict:
    """Push current branch commits to configured remote."""
    real = _validate_folder(folder)
    if not _inside_work_tree(real):
        raise ProjectError("project_git_unavailable")
    code, out, err, _tr = _run_git(["push"], real, env=environment, push=True, timeout=60.0)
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
        ["worktree", "add", "-b", branch_name, str(wt_dir), "HEAD"],
        repo_root,
        timeout=30.0,
    )
    if code != 0:
        raise ProjectError("project_git_failed", _clean_reason(err or out))
    wt_real = _ensure_within_worktrees(wt_root, wt_dir)
    return {
        "path": str(wt_real),
        "branch": branch_name,
        "base_sha": base_sha,
        "base_branch": base_branch,
        "repo_root": repo_root,
    }


def remove_worktree(repo_folder: str, worktree_path: str, data_dir: Path, branch: str | None = None) -> None:
    """Best-effort removal of isolated worktree directory and branch (strictly confined under worktrees_root)."""
    wt_target: Path | None = None
    try:
        wt_root = worktrees_root(data_dir)
        wt_target = _ensure_within_worktrees(wt_root, worktree_path)
        st = os.lstat(wt_target)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            wt_target = None
    except (ProjectError, OSError):
        wt_target = None
    try:
        repo_real = _validate_folder(repo_folder)
        if _inside_work_tree(repo_real) and wt_target is not None:
            _run_git(["worktree", "remove", "--force", str(wt_target)], repo_real, timeout=15.0)
            _run_git(["worktree", "prune"], repo_real, timeout=10.0)
    except ProjectError:
        pass
    if wt_target is not None and not os.path.islink(wt_target) and wt_target.exists():
        try:
            st_after = os.lstat(wt_target)
            if not stat.S_ISLNK(st_after.st_mode) and stat.S_ISDIR(st_after.st_mode) and st_after.st_uid == os.getuid():
                shutil.rmtree(wt_target)
        except OSError:
            pass
    if branch and _WORKTREE_BRANCH_RE.fullmatch(branch):
        try:
            repo_real = _validate_folder(repo_folder)
            if _inside_work_tree(repo_real):
                _run_git(["branch", "-D", branch], repo_real, timeout=10.0)
        except ProjectError:
            pass


def merge_worktree(repo_folder: str, worktree_path: str, branch: str, data_dir: Path,
                   commit_message: str | None = None, expected_base_branch: str | None = None) -> dict:
    """Commit any uncommitted worktree changes, merge `branch` into base repo, and clean up worktree."""
    if not isinstance(branch, str) or not _WORKTREE_BRANCH_RE.fullmatch(branch):
        raise ProjectError("invalid", "Invalid worktree branch")
    repo_root = _ensure_repo_root(repo_folder)
    _check_safe_filters(repo_root)
    wt_root = worktrees_root(data_dir)
    wt_real = _ensure_within_worktrees(wt_root, worktree_path)
    if not _inside_work_tree(str(wt_real)):
        raise ProjectError("project_git_unavailable")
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
    return {"commit": head_sha(repo_root), "merged": True}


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
