"""Read-only Agent Client Protocol (ACP) readiness and local host-client detection.

Never executes external binaries during scans and never reads credential files.
Bounded O_NOFOLLOW + fstat reads only.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from pathlib import Path

MAX_CONFIG_BYTES = 256 * 1024
MAX_LIST_ENTRIES = 300
_CREDENTIAL_NAMES = frozenset({"auth.json", ".credentials.json", "credentials.json"})


def _safe_dir_exists(path: Path, uid: int) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid in (uid, 0)


def _safe_read_text(path: Path, uid: int, limit: int = MAX_CONFIG_BYTES) -> str | None:
    if path.name in _CREDENTIAL_NAMES:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_nlink != 1:
            return None
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(limit + 1)
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if len(data) > limit:
        return None
    return data.decode("utf-8", "replace")


def _strip_jsonc(text: str) -> str:
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
            out.append(c)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        else:
            out.append(c)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _safe_read_json(path: Path, uid: int) -> dict:
    text = _safe_read_text(path, uid)
    if text is None:
        return {}
    try:
        parsed = json.loads(_strip_jsonc(text) if path.suffix == ".jsonc" or "//" in text else text)
    except (ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _safe_list_names(folder: Path, uid: int, limit: int = MAX_LIST_ENTRIES) -> list[str]:
    if not _safe_dir_exists(folder, uid):
        return []
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return []
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
            return []
        entries = os.listdir(fd)
        return entries[:limit]
    except OSError:
        return []
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def detect_agent_acp(command: str, harness=None, *, installed: bool | None = None,
                     which=shutil.which) -> dict:
    """Return read-only ACP metadata and readiness for one agent."""
    if harness is None and command:
        import harnesses
        harness = harnesses.get(command)
    acp = getattr(harness, "acp", None) if harness is not None else None
    if not isinstance(acp, dict) or not acp:
        return {"supported": False, "ready": False, "project_ready": False}
    argv = [word for word in acp.get("argv") or () if isinstance(word, str) and word]
    companion = acp.get("companion") if isinstance(acp.get("companion"), str) else ""
    if installed is None:
        installed = bool(command and which(command))
    companion_installed = bool(which(companion)) if companion else bool(installed)
    ready = bool(installed and argv and companion_installed)
    project_ready = bool(ready and acp.get("project_enforced") is True)
    capabilities = {str(k): bool(v) for k, v in (acp.get("capabilities") or {}).items()
                    if isinstance(k, str) and isinstance(v, bool)}
    try:
        protocol_version = max(1, int(acp.get("protocol_version", 1)))
    except (TypeError, ValueError):
        protocol_version = 1
    result = {
        "supported": True,
        "ready": ready,
        "project_ready": project_ready,
        "protocol_version": protocol_version,
        "companion": companion or None,
        "companion_installed": companion_installed,
        "capabilities": capabilities,
        "argv": argv,
    }
    return result


def _has_acp_key(data: dict) -> bool:
    for key in data:
        low = str(key).lower()
        if "acp" in low or key in ("agent_servers", "agent"):
            return True
    return False


def detect_acp_clients(home: Path | None = None, which=shutil.which) -> list[dict]:
    """Read-only filesystem and PATH inspection for ACP-capable local editors/IDEs."""
    root = Path(home) if home is not None else Path.home()
    uid = os.getuid()
    clients: list[dict] = []

    zed_dir = root / ".config/zed"
    zed_json = _safe_read_json(zed_dir / "settings.json", uid)
    zed_configured = "agent_servers" in zed_json or "agent" in zed_json
    zed_installed = bool(which("zed") or which("zeditor")) or _safe_dir_exists(zed_dir, uid)
    if zed_installed or zed_configured:
        clients.append({
            "id": "zed",
            "name": "Zed",
            "installed": zed_installed,
            "acp_configured": zed_configured,
        })

    nvim_dir = root / ".config/nvim"
    nvim_lazy = _safe_list_names(root / ".local/share/nvim/lazy", uid)
    nvim_acp = any(
        any(tok in entry.lower() for tok in ("avante", "codecompanion", "acp"))
        for entry in nvim_lazy
    )
    nvim_installed = bool(which("nvim")) or _safe_dir_exists(nvim_dir, uid)
    if nvim_installed or nvim_acp:
        clients.append({
            "id": "neovim",
            "name": "Neovim",
            "installed": nvim_installed,
            "acp_configured": nvim_acp,
        })

    jb_entries = _safe_list_names(root / ".config/JetBrains", uid, limit=64)
    jb_installed = bool(jb_entries)
    if jb_installed:
        clients.append({
            "id": "jetbrains",
            "name": "JetBrains IDEs",
            "installed": True,
            "acp_configured": False,
        })

    for cid, name, bins, cfg_file, ext_dir in (
        ("vscode", "VS Code", ("code", "codium"), ".config/Code/User/settings.json", ".vscode/extensions"),
        ("cursor", "Cursor", ("cursor",), ".config/Cursor/User/settings.json", ".cursor/extensions"),
    ):
        cfg = _safe_read_json(root / cfg_file, uid)
        exts = _safe_list_names(root / ext_dir, uid)
        configured = _has_acp_key(cfg) or any("acp" in entry.lower() for entry in exts)
        present = any(which(b) for b in bins) or bool(cfg) or bool(exts)
        if present or configured:
            clients.append({
                "id": cid,
                "name": name,
                "installed": present,
                "acp_configured": configured,
            })

    return clients
