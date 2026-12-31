"""Install, update and uninstall local LLM runtimes in a folder of the user's
choice, without a password (the "user folder" install).

Layout, the same for every runtime this module installs:

    <program folder>/v0.40.4/…        one folder per version
    <program folder>/current -> v0.40.4
    <program folder>/.ai-agents-map   marker: installed here, may be updated/removed
    ~/.local/bin/<command> -> <program folder>/current/bin/<command>
    ~/.config/<runtime>/server.env    address, model folder, GPU choice
    ~/.config/systemd/user/<runtime>.service

The service and settings files start with Installer.owner_line(): the installer replaces or removes
only a file with that first line (or one an earlier version wrote for an install it still has, see
Installer.owns), never one of the user's or another program's: install and update refuse before
anything is downloaded, uninstall leaves it (and its service) alone.

Models never live in the program folder unless the user picks that, and
uninstalling never removes the model folder.

Everything here is blocking; the popup runs it on a thread and passes a
progress(fraction, text) callback and a cancelled() check.
"""

import ctypes
import datetime as dt
import errno
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import ai_core
import harnesses
import providers
import release_pins

HOME = Path.home()
BIN_DIR = HOME / ".local/bin"
UNIT_DIR = HOME / ".config/systemd/user"
MARKER = ".ai-agents-map"
LEGACY_MARKER = ".ai-agents-map"   # the GTK app's installs: still recognised, never written
API_TIMEOUT = 20
MAX_DOWNLOAD = 8 * 1024 ** 3      # when a release does not name its size
MAX_UNPACKED = 20 * 1024 ** 3     # an unpacked release (Ollama with ROCm is a few GB)
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class Cancelled(Exception):
    pass


class DownloadError(RuntimeError):
    """The connection broke off: trying again resumes the download (jobs.retryable)."""


@dataclass
class Release:
    version: str
    assets: list = field(default_factory=list)   # [(name, url, size)]
    digests: dict = field(default_factory=dict)  # name -> SHA-256 (or SHA-512) hex the release lists for it

    @property
    def size(self) -> int:
        return sum(size for _name, _url, size in self.assets)

    def to_json(self) -> dict:
        return {"version": self.version, "assets": [list(a) for a in self.assets], "digests": dict(self.digests)}

    @classmethod
    def from_json(cls, data: dict) -> "Release":
        """A release kept by jobs.py (own 0600 file): checked again before use."""
        version = str(data.get("version", ""))
        if not NAME_RE.fullmatch(version):
            raise ValueError("bad release")
        assets = []
        for item in data.get("assets", [])[:8]:
            name, url, size = str(item[0]), str(item[1]), int(item[2])
            if not NAME_RE.fullmatch(name) or not url.startswith("https://") or size < 0:
                raise ValueError("bad release")
            assets.append((name, url, size))
        digests = {str(k): str(v) for k, v in (data.get("digests") or {}).items()
                   if re.fullmatch(r"[0-9a-f]{64}|[0-9a-f]{128}", str(v))}
        return cls(version, assets, digests)


@dataclass
class Gpu:
    vendor: str = "cpu"      # "amd", "nvidia", "cpu"
    name: str = ""
    index: int | None = None # HIP/CUDA device index of the largest card, when there are several
    count: int = 0
    vram: int = 0            # bytes, of the chosen card


# --- what is on this machine --------------------------------------------------------------

def _nvidia_vram() -> dict:
    """PCI slot (0000:01:00.0) → video memory in bytes, from nvidia-smi: the NVIDIA
    driver has no mem_info_vram_total in sysfs."""
    try:
        out, ok = ai_core.read_bounded_output(["nvidia-smi", "--query-gpu=pci.bus_id,memory.total",
                                               "--format=csv,noheader,nounits"], max_bytes=4096, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {}
    found = {}
    for line in out.decode("utf-8", "replace").splitlines() if ok else []:
        bus, _sep, total = line.partition(",")
        try:
            mib = float(total.strip())
            if not math.isfinite(mib) or mib < 0 or mib > 16 * 1024 * 1024:
                continue
            found[bus.strip().lower()[-12:]] = int(mib * 1024 ** 2)
        except (ValueError, OverflowError):
            continue
    return found


def detect_gpu() -> Gpu:
    """The graphics card a runtime should use: the one with the most video memory."""
    cards = []
    nvidia = None
    for device in sorted(Path("/sys/class/drm").glob("card[0-9]*/device")):
        try:
            vendor = (device / "vendor").read_text().strip()
            vram = int((device / "mem_info_vram_total").read_text().strip()) if (device / "mem_info_vram_total").exists() else 0
            slot = device.resolve().name
        except (OSError, ValueError):
            continue
        if vendor == "0x10de" and not vram:
            nvidia = _nvidia_vram() if nvidia is None else nvidia
            vram = nvidia.get(slot.lower(), 0)
        if vendor in ("0x1002", "0x10de") and not any(c[2] == slot for c in cards):
            cards.append((vendor, vram, slot))
    if not cards:
        return Gpu()
    cards.sort(key=lambda c: c[2])            # ROCm and CUDA number cards in PCI order
    vendor, vram, _slot = max(cards, key=lambda c: c[1])
    same = [c for c in cards if c[0] == vendor]
    gpu = Gpu("amd" if vendor == "0x1002" else "nvidia", count=len(same), vram=vram)
    gpu.index = same.index((vendor, vram, _slot)) if len(same) > 1 else None
    try:
        out, ok = ai_core.read_bounded_output(["lspci", "-D"], max_bytes=256 * 1024, timeout=5)
        if ok:
            lines = [l for l in out.decode("utf-8", "replace").splitlines() if re.search(r"VGA|Display|3D", l)]
            slot_prefix = _slot.lower() + " "
            by_slot = next((l.split(": ", 1)[-1] for l in lines if l.lower().startswith(slot_prefix)), "")
            if by_slot:
                gpu.name = by_slot[:120]
            else:
                names = [l.split(": ", 1)[-1] for l in lines]
                brand = ("AMD", "ATI") if gpu.vendor == "amd" else ("NVIDIA",)   # not the Intel chip beside it
                gpu.name = next((n for n in names if any(b in n for b in brand)), "")[:120]
    except (OSError, subprocess.SubprocessError):
        pass
    return gpu


def free_bytes(folder: Path) -> int:
    """Free space where folder is (or would be created)."""
    probe = folder
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return 0


# Paths go into systemd units and EnvironmentFile lines: no specifiers (%), quotes,
# backslashes, $ or control characters there.
_UNIT_SAFE = re.compile(r"^[^\x00-\x1f\x7f%\"'\\$`]+$")


def check_env_value(value: str):
    if not _UNIT_SAFE.match(value or "x") or len(value) > 1024:
        raise ValueError("this path has characters a service file cannot hold (% \" ' \\ $ `)")


def unit_path(path) -> str:
    """A path as one argument of a service file: checked (no % " ' \\ $ ` or control
    characters), then in double quotes, so spaces stay inside it."""
    check_env_value(str(path))
    return f'"{path}"'


def check_folder(text: str) -> Path:
    """A folder the user typed: absolute (or ~), no control characters, ours to write."""
    text = (text or "").strip()
    if not text or len(text) > 1024 or not _UNIT_SAFE.match(text):
        raise ValueError("not a folder path (no % \" ' \\ $ ` or control characters)")
    path = Path(os.path.expanduser(text))
    if not path.is_absolute():
        raise ValueError("the folder must be an absolute path")
    if path in (Path("/"), HOME) or str(path).startswith(("/usr", "/etc", "/bin", "/sbin", "/boot", "/proc", "/sys", "/dev")):
        raise ValueError("choose a folder of your own")
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if not os.access(probe, os.W_OK):
        raise ValueError(f"{probe} is not writable")
    return path


def check_trusted(path: Path) -> None:
    """The program folder must be safe from other accounts all the way: the path is resolved here
    one part at a time, as the kernel would, and every folder and every link met on the way
    (also links inside a link's target) must belong to this account or root; a folder others may
    write must have the sticky bit (as /tmp) so they cannot rename or replace what is in it, and
    the program folder itself must be writable only by this account (and not be a link itself).
    So nobody else can swap a part of the path while it is used. Parts not there yet are created
    by claim() inside the last checked folder, which checks again afterwards. Raises RuntimeError."""
    written = os.path.expanduser(str(path))
    if not os.path.isabs(written):
        raise RuntimeError(f"{path}: the program folder must be an absolute path")
    if ".." in Path(written).parts:
        raise RuntimeError(f"{path}: no '..' in the program folder's path")
    me = os.getuid()

    def owned(where: Path, st) -> None:
        if st.st_uid not in (0, me):
            raise RuntimeError(f"{where} belongs to another account; choose a folder of your own")

    def folder_ok(where: Path, st, leaf: bool) -> None:
        if not stat.S_ISDIR(st.st_mode):
            raise RuntimeError(f"{where} is not a folder; nothing was installed")
        others_write = st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        if others_write and (leaf or not st.st_mode & stat.S_ISVTX):
            raise RuntimeError(f"other accounts can change {where}; choose a folder only you can write")

    current = Path("/")
    st = os.lstat(current)
    owned(current, st)
    folder_ok(current, st, leaf=False)
    # (name, the last part as written?) — the program folder itself may not be a link.
    names = list(Path(written).parts[1:])
    parts = [(name, i == len(names) - 1) for i, name in enumerate(names)]
    hops = 0
    while parts:
        name, last_written = parts.pop(0)
        if name in ("", "."):
            continue
        if name == "..":                     # only from a link's target: current is a checked folder
            current = current.parent
            continue
        nxt = current / name
        try:
            st = os.lstat(nxt)
        except FileNotFoundError:
            return                           # the rest is created by claim() in `current` (checked)
        except OSError as error:
            raise RuntimeError(f"{nxt}: {error}") from error
        owned(nxt, st)
        if stat.S_ISLNK(st.st_mode):
            if last_written:
                raise RuntimeError(f"{nxt} is a link; choose the folder itself")
            hops += 1
            if hops > 40:
                raise RuntimeError(f"{path}: too many links")
            target = os.readlink(nxt)
            if os.path.isabs(target):
                current = Path("/")
            parts = [(p, False) for p in Path(target).parts if p != "/"] + parts
            continue
        folder_ok(nxt, st, leaf=not parts)
        current = nxt


class VerifiedFile(type(Path())):
    """A downloaded release file that was opened once and checked through that descriptor: its
    path is /proc/<pid>/fd/<n>, so every later read (archive checks, tar, a copy, running an
    AppImage to unpack it) gets those very bytes, whatever happens to the name meanwhile.
    `asset_name` is the release file's name (its kind: .tar.zst, .AppImage…)."""

    def __init__(self, fd: int, asset_name: str):
        super().__init__(f"/proc/{os.getpid()}/fd/{fd}")
        self.fd = fd
        self.asset_name = asset_name

    @property
    def name(self):                     # the release file's name, not the descriptor number
        return self.asset_name

    def with_segments(self, *parts):    # derived paths are plain paths
        return Path(*parts)


def open_verified(path: Path, digest: str) -> VerifiedFile:
    """Open a downloaded file (no link, this account's own regular file with one name) and check
    its bytes against `digest` through that descriptor. Close it with os.close(file.fd)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        raise RuntimeError(f"{path.name}: {error}; nothing was installed") from error
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise RuntimeError(f"{path.name} is not this account's own download; nothing was installed")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):      # others could change its bytes in place
            raise RuntimeError(f"other accounts can write {path.name}; nothing was installed")
        if _sha256_of_fd(fd, digest) != digest:
            raise RuntimeError(f"{path.name} does not match the release's checksum; nothing was installed")
        return VerifiedFile(fd, path.name)
    except BaseException:
        os.close(fd)
        raise


# --- downloads ------------------------------------------------------------------------------------

def _hasher(expected: str = ""):
    """The hash a release's checksum is in: SHA-512 for 128 hex digits, else SHA-256."""
    return hashlib.sha512() if len(expected) == 128 else hashlib.sha256()


def sha256_of(path: Path, expected: str = "") -> str:
    """The file's SHA-256 (or SHA-512 when `expected` is one), to compare with `expected`."""
    digest = _hasher(expected)
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def own_regular_file(path: Path) -> bool:
    """A regular file of this account with one name (not a link, not someone else's, not a hard
    link that another name could change): only such a file is resumed, kept or read as ours."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == 1


def open_staging(partial: Path) -> int:
    """The download's staging file, never through a link: created new and exclusively, or, to
    resume, an existing one that is this account's own regular file with one name. New files get
    0644 within the umask, as curl gave them (a model folder may be shared on purpose)."""
    flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        return os.open(partial, flags | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        pass
    try:
        fd = os.open(partial, flags)            # a link at that name fails here (ELOOP)
    except OSError as error:
        raise RuntimeError(f"{partial.name} is not a file this download can continue: {error}") from error
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
        os.close(fd)
        raise RuntimeError(f"{partial.name} in {partial.parent} is not this account's own download; "
                           "remove it and try again")
    return fd


def _sha256_of_fd(fd: int, expected: str = "") -> str:
    digest = _hasher(expected)
    offset = 0
    while block := os.pread(fd, 1024 * 1024, offset):
        digest.update(block)
        offset += len(block)
    return digest.hexdigest()


def staging_path(target: Path, sha256: str = "") -> Path:
    """Where target's bytes are staged. With a checksum the staging name carries it
    (`<target>.<first 16 hex digits>.part`), so an unfinished download is only ever resumed by a
    download of the same bytes, never by another file (or another revision) of the same name."""
    if not sha256:
        return target.with_name(target.name + ".part")
    name = f"{target.name}.{sha256[:16].lower()}.part"
    if len(name.encode("utf-8", "surrogateescape")) > 255:     # a long file name: the checksum alone
        name = f".download-{sha256[:40].lower()}.part"
    return target.with_name(name)


def download(url: str, target: Path, size: int, progress, cancelled, done_before: int = 0, total: int = 0,
             sha256: str = "", replace: bool = True):
    """curl into target, reporting how far along (of total bytes) it is. With sha256
    the file only becomes target when its bytes match it (else it is deleted).

    The bytes go into a staging file (staging_path) that this function opens itself (open_staging:
    exclusive and no-follow, or an own regular file to resume); curl writes to that open file on its
    standard output and never opens a path. The file is checked through the same descriptor and only
    renamed into place while the name still points at it. replace=False never replaces a file that
    is already at target (RuntimeError instead; the finished download is removed)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = staging_path(target, sha256)
    limit_bytes = size or MAX_DOWNLOAD
    fd = open_staging(partial)
    try:
        have = os.fstat(fd).st_size
        if have > limit_bytes:                  # more than announced: start again
            os.ftruncate(fd, 0)
            have = 0
        # A checked download's staging file that already holds every announced byte (stopped after
        # the download, before it was placed) is not asked for again (a range past the end fails);
        # its checksum decides below, as for any download.
        if not (size and sha256 and have == size):
            # The size from the release list caps the download (a wrong or endless body stops there).
            # Deadlines in curl itself: connection setup, a transfer that stalls or only trickles (below
            # 1 KiB/s for a minute), and the whole transfer (resumable: Install again continues).
            argv = ["curl", "-fsSL", "--proto", "=https", "--proto-redir", "=https", "--max-redirs", "5",
                    "--max-filesize", str(limit_bytes), "--connect-timeout", str(CONNECT_TIMEOUT),
                    "--speed-limit", "1024", "--speed-time", str(STALL_SECONDS), "--max-time", str(TRANSFER_TIMEOUT)]
            if have:
                argv += ["-C", str(have)]           # resume at the checked size of our own file
            proc = subprocess.Popen([*argv, "--", url], stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.PIPE)
            deadline = time.monotonic() + TRANSFER_TIMEOUT + 60      # curl's own --max-time, plus a margin
            try:
                while proc.poll() is None:
                    if cancelled():
                        raise Cancelled()
                    if time.monotonic() > deadline:
                        raise DownloadError("the download took too long; Install again continues it")
                    have = os.fstat(fd).st_size
                    if have > limit_bytes:
                        raise RuntimeError("the download is larger than announced")
                    if total or size:
                        progress((done_before + have) / max(1, total or size), None)
                    else:
                        # No size announced: a bar that keeps moving but never reaches the end, and the MB.
                        progress(have / (have + 200 * 1024 * 1024), f"{have // (1024 * 1024)} MB")
                    time.sleep(0.4)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()                     # reaped on cancel, error and deadline alike
            try:
                error_text = proc.stderr.read(400).decode("utf-8", "replace").strip()
            finally:
                proc.stderr.close()
            if proc.returncode != 0:
                raise DownloadError(f"download failed: {error_text}")
        st = os.fstat(fd)
        if size and st.st_size != size:
            raise DownloadError("download incomplete")
        if sha256 and _sha256_of_fd(fd, sha256) != sha256:
            os.ftruncate(fd, 0)
            _remove_if_same(partial, st)
            raise RuntimeError(f"{target.name} does not match the release's checksum; nothing was installed")
        os.fsync(fd)
        try:
            now = os.lstat(partial)
        except OSError:
            now = None
        if now is None or (now.st_dev, now.st_ino) != (st.st_dev, st.st_ino):
            raise RuntimeError(f"{partial.name} was replaced while downloading; nothing was kept")
        if replace:
            os.replace(partial, target)
        else:
            _place_new(partial, target, st)
    finally:
        os.close(fd)


class TargetExists(RuntimeError):
    """A file of that name is already where a download was to go; it was left as it is."""


def _place_new(partial: Path, target: Path, st) -> None:
    """Give the finished staging file target's name only if no file has that name, atomically:
    a hard link (fails when the name exists) and the staging name removed, or, on a file system
    without hard links (e.g. exFAT), renameat2 with RENAME_NOREPLACE. Where neither works the
    download stops and any file at target stays as it is (the staging file is kept)."""
    def exists():
        _remove_if_same(partial, st)
        return TargetExists(f"{target.parent} already has a file named {target.name}; it was left as it is")

    try:
        os.link(partial, target, follow_symlinks=False)
    except FileExistsError:
        raise exists() from None
    except OSError:                              # no hard links here: an atomic rename that never replaces
        error = _rename_noreplace(partial, target)
        if error == 0:
            return
        if error == errno.EEXIST:
            raise exists() from None
        raise RuntimeError(f"{target.parent} cannot take {target.name} without risking a file of that name "
                           f"({os.strerror(error)}); nothing was replaced") from None
    _remove_if_same(partial, st)


RENAME_NOREPLACE = 1
AT_FDCWD = -100


def _rename_noreplace(source: Path, target: Path) -> int:
    """renameat2(source, target, RENAME_NOREPLACE): 0 when renamed, else the errno (EEXIST when
    target exists; ENOSYS when the C library has no renameat2)."""
    import ctypes
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = libc.renameat2
    except (OSError, AttributeError):
        return errno.ENOSYS
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    if renameat2(AT_FDCWD, os.fsencode(source), AT_FDCWD, os.fsencode(target), RENAME_NOREPLACE) == 0:
        return 0
    return ctypes.get_errno() or errno.EIO


def _remove_if_same(path: Path, st):
    try:
        now = os.lstat(path)
    except OSError:
        return
    if (now.st_dev, now.st_ino) == (st.st_dev, st.st_ino):
        path.unlink(missing_ok=True)


MAX_ENTRIES = 200_000            # files, folders and links in one release archive
CONNECT_TIMEOUT = 30             # seconds for curl to reach the release server
STALL_SECONDS = 60               # a download slower than 1 KiB/s for this long stops
TRANSFER_TIMEOUT = 6 * 3600      # seconds for one release file in all (the largest are a few GB)


def check_archive(archive: Path, limit: int = 0, max_entries: int = MAX_ENTRIES):
    """Before anything is unpacked: the archive's entries, read as a stream twice (nothing written),
    must add up to at most `limit` bytes (MAX_UNPACKED) and MAX_ENTRIES entries; names and link
    targets must stay inside the folder (no absolute path, no "..", no device or FIFO), and nothing
    may lead through a symbolic link of the archive itself: no member below one, no link whose target
    passes one (`a -> .` then `b -> a/..` would point outside), whatever the order. Raises."""
    import posixpath
    import tarfile
    limit = limit or MAX_UNPACKED

    def members():
        try:
            with tarfile.open(archive, "r|*") as stream:
                for count, member in enumerate(stream, 1):
                    if count > max_entries:
                        raise RuntimeError("the archive holds too many files")
                    yield member
        except tarfile.TarError as error:
            raise RuntimeError(f"not a readable archive: {error}") from None

    links = set()                                   # every symbolic link's own path
    for member in members():
        if member.issym():
            links.add(posixpath.normpath(member.name.rstrip("/")))

    def through_link(path: str) -> bool:
        parts = path.split("/")
        return any("/".join(parts[:i]) in links for i in range(1, len(parts)))

    def walk(start: list, target: str) -> str | None:
        """Where `target` leads from the folder `start`, one part at a time as the file system would:
        None when it passes one of the archive's links on the way (only its last part may be one: a
        chain such as libx.so -> libx.so.1 -> libx.so.1.2) or climbs above the archive's folder."""
        here = list(start)
        names = [part for part in target.split("/") if part not in ("", ".")]
        for index, part in enumerate(names):
            if part == "..":
                if not here:
                    return None
                here.pop()
                continue
            here.append(part)
            if index < len(names) - 1 and "/".join(here) in links:
                return None
        return "/".join(here)

    total = 0
    for member in members():
        name = member.name.rstrip("/")
        if name.startswith("/") or ".." in name.split("/"):
            raise RuntimeError(f"the archive names a path outside its folder: {name[:80]}")
        name = posixpath.normpath(name)
        if through_link(name):
            raise RuntimeError(f"the archive writes through one of its links: {name[:80]}")
        if member.issym() or member.islnk():
            if member.linkname.startswith("/"):
                raise RuntimeError(f"the archive links outside its folder: {name[:80]}")
            start = name.split("/")[:-1] if member.issym() else []      # a hard link's target: from the top
            target = walk(start, member.linkname)
            if target is None or (member.islnk() and (not target or target in links)):
                raise RuntimeError(f"the archive links outside its folder or through a link: {name[:80]}")
        elif not (member.isfile() or member.isdir()):
            raise RuntimeError(f"the archive holds a device or pipe: {name[:80]}")
        total += max(0, member.size)
        if total > limit:
            raise RuntimeError("the archive unpacks to more than the release limit")


def extract(archive: Path, folder: Path):
    check_archive(archive)                 # sizes, names and links first: nothing written for a bad one
    folder.mkdir(parents=True, exist_ok=True)
    flag = "--zstd" if archive.name.endswith(".zst") else "-z" if archive.name.endswith((".tgz", ".gz")) else ""
    argv = ["tar", "-x", "-f", str(archive), "-C", str(folder), "--no-same-owner", "--no-same-permissions"] \
        + ([flag] if flag else [])
    try:
        out, ok = ai_core.read_bounded_output(argv, max_bytes=64 * 1024, timeout=1800, merge_stderr=True)
        if not ok:
            raise RuntimeError(f"unpacking failed: {out.decode('utf-8', 'replace').strip()[:300]}")
        check_unpacked_size(folder)
    except BaseException:                  # failed, too large or cancelled: the partial folder goes
        shutil.rmtree(folder, ignore_errors=True)
        raise


# --- files and services ------------------------------------------------------------------------------

def _write(path: Path, text: str, mode: int = 0o644):
    if path.suffix in (".service", ".desktop") and ("%" in text.replace(" %U", "")
                                                   or any(ord(c) < 32 and c != "\n" for c in text)):
        raise ValueError(f"{path.name}: a path holds characters a service file cannot have")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _systemctl(*args) -> tuple[bool, str]:
    out, ok = ai_core.read_bounded_output(["systemctl", "--user", *args], max_bytes=64 * 1024, timeout=60,
                                          merge_stderr=True)
    return ok, out.decode("utf-8", "replace").strip()[:300]


def check_unpacked_size(folder: Path, limit: int = 0):
    """An unpacked release larger than MAX_UNPACKED (a crafted archive) is removed again."""
    limit = limit or MAX_UNPACKED
    total = 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
            if total > limit:
                shutil.rmtree(folder, ignore_errors=True)
                raise RuntimeError("the unpacked release is too large")


def read_env(path: Path) -> dict:
    values = {}
    try:
        text = ai_core.read_head(path, 65536).decode("utf-8", "replace")
    except OSError:
        return values
    for key, value in re.findall(r"^\s*([A-Z_][A-Z0-9_]*)=(.*)$", text, re.MULTILINE):
        values[key] = value.strip().strip("'\"")
    return values


def set_env_value(path: Path, key: str, value: str, first_line: str = ""):
    """Change (or add) one KEY=value line, keeping everything else in the file (a new file starts
    with `first_line`)."""
    check_env_value(value)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = first_line + "\n" if first_line else ""
    line = f"{key}={value}"
    if re.search(rf"^\s*{key}=", text, re.MULTILINE):
        text = re.sub(rf"^\s*{key}=.*$", lambda _m: line, text, count=1, flags=re.MULTILINE)
    else:
        text = text.rstrip("\n") + ("\n" if text.strip() else "") + line + "\n"
    _write(path, text, 0o600)


# --- installers ------------------------------------------------------------------------------------

def unpack_appimage(archive: Path, folder: Path):
    """An AppImage whose SHA-256 was checked against its release (Installer.install):
    its own --appimage-extract, so FUSE is not needed."""
    archive.chmod(0o755)
    try:
        import mcp_scan                   # its own program, run closed in (bubblewrap)
        ok = ai_core.run_with_disk_budget(mcp_scan.extract_argv(archive, folder), str(folder), MAX_UNPACKED,
                                          timeout=900)                        # stopped as soon as it gets larger
        if not ok:
            raise RuntimeError("unpacking the AppImage failed")
        check_unpacked_size(folder)
    except BaseException:                  # over the budget, too slow, failed or cancelled: nothing of it stays
        shutil.rmtree(folder, ignore_errors=True)
        raise


class Installer:
    """What all user-folder installs share: version folders, `current`, the
    command in ~/.local/bin, a settings file, a user service, uninstall
    without the models. Subclasses say where releases come from and how they
    start."""
    key = name = command = service = ""
    bin_rel = ""                 # the command inside a version folder
    env_file: Path = HOME
    address = ""
    has_service = True
    login_default = False        # the install page's "Start at login" switch
    uses_models = True           # False: an agent (no model folder)
    builds: tuple = ()           # (key, label) choices, first = default for the card (see default_build)
    can_install = True           # False: no checksummed release to install from (only Uninstall of an earlier install)

    @property
    def default_folder(self) -> Path:
        return HOME / ".local/share/ai-agents-map" / self.key

    def default_build(self, gpu: Gpu) -> str:
        return self.builds[0][0] if self.builds else ""

    # where releases come from
    def latest(self, gpu: Gpu, build: str = "") -> Release:
        raise NotImplementedError

    # how a downloaded asset becomes a version folder
    def unpack(self, archive: Path, folder: Path):
        extract(archive, folder)

    def env_text(self, models: Path | None, gpu: Gpu) -> str:
        return ""

    def unit_text(self, models: Path | None) -> str:
        return ""

    def configure(self, models: Path | None):
        """Anything besides the settings file and the service (LM Studio: its own settings)."""

    def models_folder(self) -> str:
        return ""

    def set_models_folder_value(self, models: Path):
        raise NotImplementedError

    # its service and settings files: only ours are replaced or removed ------------------------------

    def unit_file(self) -> Path | None:
        return UNIT_DIR / f"{self.service}.service" if self.has_service and self.service else None

    def has_env_file(self) -> bool:
        return self.env_file not in (HOME, Installer.env_file)     # HOME: it has none

    def own_files(self) -> list[Path]:
        """The service and settings files this installer writes."""
        return [p for p in (self.env_file if self.has_env_file() else None, self.unit_file()) if p is not None]

    def owner_line(self) -> str:
        return (f"# Written by AI Agents Map (ubruckhaus.ai-agents-map) for {self.key}: it replaces or removes "
                f"only files that start with this line.")

    def owns(self, path: Path) -> bool | None:
        """None: no file there; True: a file of ours (its first line is owner_line(), or one an
        earlier version wrote for the install still here: legacy_owned); False: anything else (the
        user's or another program's file, a link, a folder, unreadable)."""
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return None
        except OSError:
            return False
        if not stat.S_ISREG(info.st_mode):
            return False
        try:
            head = ai_core.read_head(path, 64 * 1024, follow=False).decode("utf-8", "replace")
        except OSError:
            return False
        return head.split("\n", 1)[0] == self.owner_line() or self.legacy_owned(path, head)

    def legacy_owned(self, path: Path, head: str) -> bool:
        """A file AI Agents Map 2.3.7 or earlier wrote (before the owner line), for the install that
        is still here: its unit names it as installed by AI Agents Map and starts this install's
        program; its settings file starts with the line those versions wrote."""
        folder = self.installed_folder()
        if folder is None:
            return False
        lines = head.splitlines()
        if path == self.unit_file():
            described = any(l.startswith("Description=") and l.endswith("(installed by AI Agents Map)") for l in lines)
            starts = [l for l in lines if l.startswith("ExecStart=")]
            ours = (str(BIN_DIR / self.command), str(folder))
            return described and len(starts) == 1 and any(f'"{o}' in starts[0] for o in ours)
        return bool(lines) and lines[0].startswith("# Written by AI Agents Map")

    def check_own_files(self):
        """Before an install, update or change writes them: no foreign file in their place."""
        for path in self.own_files():
            if self.owns(path) is False:
                raise RuntimeError(f"{path} was not written by AI Agents Map, which does not replace it; nothing "
                                   f"was changed. Move it away (or remove it) and try again.")

    def write_own(self, path: Path, text: str, mode: int = 0o644):
        """Write one of own_files(), starting with owner_line(); never over a foreign file."""
        if self.owns(path) is False:
            raise RuntimeError(f"{path} was not written by AI Agents Map, which does not replace it; nothing "
                               f"was changed. Move it away (or remove it) and try again.")
        _write(path, self.owner_line() + "\n" + text, mode)

    def set_env(self, key: str, value: str):
        """One KEY=value in its settings file; never in a foreign one."""
        if self.owns(self.env_file) is False:
            raise RuntimeError(f"{self.env_file} was not written by AI Agents Map, which does not change it; "
                               f"nothing was changed. Move it away (or remove it) and try again.")
        set_env_value(self.env_file, key, value, first_line=self.owner_line())

    def remove_own(self, path: Path) -> bool:
        """Remove one of own_files() when it is ours; a foreign one stays (False)."""
        if self.owns(path) is not True:
            return False
        path.unlink(missing_ok=True)
        return True

    # ---------------------------------------------------------------------------------------------

    def installed_folder(self) -> Path | None:
        """Our program folder, from the ~/.local/bin link (when we made it)."""
        link = BIN_DIR / self.command
        if not link.is_symlink():
            return None
        target = Path(os.readlink(link))
        for parent in target.parents:
            if parent.name == "current":
                folder = parent.parent
                return folder if (folder / MARKER).exists() or (folder / LEGACY_MARKER).exists() else None
        return None

    def current_version(self) -> str:
        folder = self.installed_folder()
        try:
            return os.readlink(folder / "current") if folder else ""
        except OSError:
            return ""

    def marker(self, folder: Path) -> dict | None:
        """The program folder's marker when it is this runtime's, else None."""
        for name in (MARKER, LEGACY_MARKER):
            try:
                path = folder / name
                if path.is_symlink() or not path.is_file() or path.stat().st_size > 64 * 1024:
                    continue
                data = json.loads(ai_core.read_whole(path, 64 * 1024, follow=False))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("runtime") == self.key:
                return data
        return None

    def claim(self, folder: Path, models: Path | None = None):
        """Make `folder` this runtime's program folder: a new or empty folder (the model folder may be
        in it: a reinstall), or one it already owns. A folder with other things in it is refused, and
        so is one that other accounts could change (check_trusted, before and after creating it)."""
        check_trusted(folder)
        folder.mkdir(parents=True, exist_ok=True, mode=0o755)
        check_trusted(folder)
        if folder.is_symlink() or not folder.is_dir():
            raise RuntimeError(f"{folder} is not a folder of its own; nothing was installed")
        mark = self.marker(folder)
        if mark is None:
            if any((folder / name).exists() or (folder / name).is_symlink() for name in (MARKER, LEGACY_MARKER)):
                raise RuntimeError(f"{folder} belongs to another install; choose an empty folder")
            if any(not holds(child, models) for child in folder.iterdir()):
                raise RuntimeError(f"{folder} is not empty; choose an empty folder of its own for {self.name}")
            mark = {"runtime": self.key, "versions": []}
        self.write_marker(folder, mark)

    def write_marker(self, folder: Path, mark: dict):
        tmp = folder / f"{MARKER}.new"
        tmp.unlink(missing_ok=True)
        tmp.write_text(json.dumps(mark) + "\n")
        os.replace(tmp, folder / MARKER)

    def record_version(self, folder: Path, version: str):
        mark = self.marker(folder) or {"runtime": self.key}
        listed = mark.get("versions")
        # An older marker without the list: the versions found the old way become the list first.
        known = listed if isinstance(listed, list) else self.versions(folder)
        known = [v for v in known if isinstance(v, str) and v != version]
        mark["versions"] = known + [version]
        self.write_marker(folder, mark)

    def check_room(self, folder: Path, models: Path | None, version: str):
        """Before anything is downloaded: the model folder is not where this install writes, and its
        download folder is a real folder of its own (a link would send the downloads elsewhere)."""
        downloads = folder / "downloads"
        if downloads.is_symlink() or (downloads.exists() and not downloads.is_dir()):
            raise RuntimeError(f"{downloads} is not a folder of its own; nothing was installed")
        for path in (downloads, folder / f".{version}.partial", folder / version):
            if holds(path, models):
                raise RuntimeError(f"the model folder {models} is inside {path}, which the install replaces; "
                                   f"choose another place for the models")

    def make_room(self, folder: Path, path: Path, models: Path | None):
        """Remove `path` before an install writes it again: only a staging or download folder, or a
        version folder this app installed; never the model folder or one that holds it."""
        if not (path.exists() or path.is_symlink()):
            return
        if holds(path, models):
            raise RuntimeError(f"{path} holds the model folder; choose another place for the models")
        if path.is_symlink() or not path.is_dir():
            raise RuntimeError(f"{path} is in the way; nothing was installed")
        name = path.name
        ours = name == "downloads" or (name.startswith(".") and name.endswith(".partial")) \
            or name in self.versions(folder)
        if path.parent != folder or not ours:
            raise RuntimeError(f"{path} was not put there by AI Agents Map; nothing was replaced")
        shutil.rmtree(path)

    def _remember_repair(self, folder: Path, backup: str, models: Path | None):
        """Keep one verified fallback. Never infer ownership from a filename alone."""
        try:
            mark = self.marker(folder)
            if mark is None:
                return
            previous = mark.pop("repair_backup", None)
            snapshot = _repair_snapshot(folder / backup)
            if snapshot is None:
                return
            mark["repair_backup"] = {"name": backup, "snapshot": snapshot}
            self.write_marker(folder, mark)
            if not isinstance(previous, dict):
                return
            name, expected = previous.get("name"), previous.get("snapshot")
            if (not isinstance(name, str) or not re.fullmatch(r"\.previous-[0-9a-f]{24}", name)
                    or name == backup or not isinstance(expected, str)):
                return
            old = folder / name
            if holds(old, models) or _repair_snapshot(old) != expected:
                return
            shutil.rmtree(old)
        except (OSError, RuntimeError):
            # A locked, moved or unreadable backup must not fail a successful repair.
            return

    def versions(self, folder: Path) -> list[str]:
        """The version folders this app installed here, oldest first. Only names the marker lists (an
        older marker without the list: the current version and folders that hold the program)."""
        mark = self.marker(folder)
        if mark is None:
            return []
        listed = mark.get("versions")
        if isinstance(listed, list):
            names = [v for v in listed if isinstance(v, str)]
        else:
            current = self.current_version_in(folder)
            names = [p.name for p in folder.iterdir() if p.name == current
                     or (p.is_dir() and not p.is_symlink() and (p / self.bin_rel).exists())]
        found = []
        for name in names:
            path = folder / name
            if NAME_RE.fullmatch(name) and not name.startswith(".") and name not in ("downloads", "models", "current") \
                    and path.is_dir() and not path.is_symlink():
                found.append(path)
        return [p.name for p in sorted(found, key=lambda p: p.stat().st_mtime)]

    def current_version_in(self, folder: Path) -> str:
        try:
            return os.readlink(folder / "current")
        except OSError:
            return ""

    def maintenance_target(self):
        """Bind a repair/update to the reviewed link, directory and recorded version."""
        folder = self.installed_folder()
        if folder is None or not folder.is_absolute():
            raise ValueError("Use the original installer for this program.")
        check_trusted(folder)
        self.check_own_files()
        current = self.current_version_in(folder)
        link = BIN_DIR / self.command
        if (current not in self.versions(folder) or
                link.readlink() != folder / "current" / self.bin_rel):
            raise ValueError("Cannot verify the active installation. Use the original installer.")
        paths = (folder, link, folder / "current", folder / current)
        return [str(folder), current, *[[st.st_dev, st.st_ino] for st in (f.lstat() for f in paths)]]

    def install(self, folder: Path, models: Path | None, start_at_login: bool, start_now: bool, gpu: Gpu,
                release: Release, progress, cancelled, *, maintenance=None):
        if not self.can_install:
            raise RuntimeError(f"{self.name} is not installed from here; use its own installer")
        missing = [name for name, _url, _size in release.assets if name not in release.digests]
        if missing:
            raise RuntimeError(f"{missing[0]}: no SHA-256 checksum to check it against; nothing was installed")
        self.check_own_files()               # before anything is downloaded
        self.claim(folder, models)
        self.check_room(folder, models, release.version)
        if models is not None and self.uses_models:
            models.mkdir(parents=True, exist_ok=True)
        downloads = folder / "downloads"
        done = 0
        for asset_name, url, size in release.assets:
            progress(done / max(1, release.size), f"download {asset_name}")
            target = downloads / asset_name
            # Continued after an interruption: a file already downloaded and checked is kept.
            if not (own_regular_file(target) and sha256_of(target, release.digests[asset_name])
                    == release.digests[asset_name]):
                download(url, target, size, progress, cancelled, done, release.size,
                         sha256=release.digests[asset_name])
            done += size
        if cancelled():
            raise Cancelled()
        progress(1.0, "unpack")
        partial = folder / f".{release.version}.partial"
        self.make_room(folder, partial, models)
        partial.mkdir()
        for asset_name, _url, _size in release.assets:
            verified = open_verified(downloads / asset_name, release.digests[asset_name])
            try:
                self.unpack(verified, partial)     # the checked bytes, not whatever has that name now
            finally:
                os.close(verified.fd)
        if not (partial / self.bin_rel).exists():
            flatten(partial)         # llama-b11658/llama-server → llama-server
        if not (partial / self.bin_rel).exists():
            raise RuntimeError(f"the download has no {self.bin_rel}")
        version_dir = folder / release.version
        backup = None
        if maintenance is not None:
            if cancelled():
                raise Cancelled()
            if maintenance != self.maintenance_target() or str(folder) != maintenance[0]:
                raise RuntimeError("The reviewed installation changed. Review it again.")
            if not (partial / self.bin_rel).is_file() or not (partial / self.bin_rel).resolve().is_relative_to(partial.resolve()):
                raise RuntimeError("The replacement command is outside the verified release.")
            if version_dir.exists():
                if release.version not in self.versions(folder):
                    raise RuntimeError("Cannot replace an unrecognized version.")
                fd = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    if not _rename_exchange(fd, partial.name, version_dir.name):
                        raise RuntimeError("Cannot safely exchange versions on this filesystem.")
                    backup = f".previous-{secrets.token_hex(12)}"
                    os.rename(partial.name, backup, src_dir_fd=fd, dst_dir_fd=fd)
                finally:
                    os.close(fd)
            else:
                os.rename(partial, version_dir)
        else:
            self.make_room(folder, version_dir, models)
            os.replace(partial, version_dir)
        self.make_room(folder, downloads, models)
        self.switch(folder, release.version)
        if maintenance is not None:
            # Keep the existing service, login preference, model folder and preset verbatim.
            if self.has_service and start_now:
                ok, message = _systemctl("restart", f"{self.service}.service")
                if not ok:
                    raise RuntimeError(f"installed, but it did not start: {message}")
            if backup is not None:
                self._remember_repair(folder, backup, models)
            return
        if self.has_env_file():
            self.write_own(self.env_file, self.env_text(models, gpu), 0o600)
        self.configure(models)
        if self.has_service:
            self.write_own(self.unit_file(), self.unit_text(models))
            _systemctl("daemon-reload")
            _systemctl("enable" if start_at_login else "disable", f"{self.service}.service")
            if start_now:
                ok, message = _systemctl("restart", f"{self.service}.service")
                if not ok:
                    raise RuntimeError(f"installed, but it did not start: {message}")

    def switch(self, folder: Path, version: str):
        self.record_version(folder, version)
        current = folder / "current"
        tmp = folder / ".current.new"
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(version)
        os.replace(tmp, current)
        BIN_DIR.mkdir(parents=True, exist_ok=True)
        link = BIN_DIR / self.command
        if (link.exists() or link.is_symlink()) and self.installed_folder() not in (None, folder):
            raise RuntimeError(f"{link} belongs to another install; not replaced")
        if link.exists() and not link.is_symlink():
            raise RuntimeError(f"{link} is a file of its own; not replaced")
        new = BIN_DIR / f".{self.command}.new"
        new.unlink(missing_ok=True)
        new.symlink_to(current / self.bin_rel)
        os.replace(new, link)

    def update(self, release: Release, gpu: Gpu, progress, cancelled, *, reviewed=None):
        if type(self).install is Installer.install:
            target = self.maintenance_target()
            if reviewed is not None and target != reviewed:
                raise RuntimeError("The installation changed. Review it again.")
            folder = Path(target[0])
            running = self.has_service and _systemctl("is-active", "--quiet", f"{self.service}.service")[0]
            models = Path(self.models_folder() or folder / "models") if self.uses_models else None
            self.install(folder, models, False, running, gpu, release, progress, cancelled, maintenance=target)
            return
        self._vendor_update(release, gpu, progress, cancelled)

    def _vendor_update(self, release: Release, gpu: Gpu, progress, cancelled):
        """New version folder, switch `current`, restart if it ran; the previous version stays as a fallback."""
        folder = self.installed_folder()
        if folder is None:
            raise RuntimeError("not installed here")
        running = self.has_service and _systemctl("is-active", "--quiet", f"{self.service}.service")[0]
        login = self.has_service and _systemctl("is-enabled", "--quiet", f"{self.service}.service")[0]
        models = Path(self.models_folder() or folder / "models") if self.uses_models else None
        self.install(folder, models, login, running, gpu, release, progress, cancelled)
        current = self.current_version_in(folder)
        for old in self.versions(folder)[:-2]:
            if old != current and not holds(folder / old, models):
                shutil.rmtree(folder / old, ignore_errors=True)
                self.forget_version(folder, old)

    def forget_version(self, folder: Path, version: str):
        mark = self.marker(folder)
        if mark is not None and isinstance(mark.get("versions"), list):
            mark["versions"] = [v for v in mark["versions"] if v != version]
            self.write_marker(folder, mark)

    def set_models_folder(self, models: Path):
        models = check_folder(str(models))      # it goes into the unit's environment file and settings
        self.check_own_files()
        models.mkdir(parents=True, exist_ok=True)
        self.set_models_folder_value(models)
        if self.has_service and self.owns(self.unit_file()) \
                and _systemctl("is-active", "--quiet", f"{self.service}.service")[0]:
            _systemctl("restart", f"{self.service}.service")

    def uninstall(self):
        """Program, link, service and its settings; never the models."""
        folder = self.installed_folder()
        if folder is None:
            raise RuntimeError("not installed by AI Agents Map; remove it the way it was installed")
        # Only its own service is stopped and removed: a unit of that name that is not ours (or none:
        # then the name may be another one's, in /usr/lib/systemd/user) stays as it is, running or not.
        if self.has_service and self.owns(self.unit_file()):
            _systemctl("stop", f"{self.service}.service")
            _systemctl("disable", f"{self.service}.service")
            self.remove_own(self.unit_file())
            _systemctl("daemon-reload")
        (BIN_DIR / self.command).unlink(missing_ok=True)
        models = Path(self.models_folder()) if self.models_folder() else None
        if models is not None:
            # Its settings go now; a reinstall offers this folder first (models_suggestions).
            kept = ai_core.setting("removed_models_folders")
            kept = dict(kept) if isinstance(kept, dict) else {}
            kept[self.key] = str(models)
            ai_core.update_settings(removed_models_folders=kept)
        if self.has_env_file():
            self.remove_own(self.env_file)       # a foreign file of that name stays
        self.unconfigure()
        # Only what this app put here: its version folders, `current`, unfinished downloads and the
        # marker. Anything else in the folder stays, and so does a model folder chosen inside it.
        for name in self.versions(folder):
            if not holds(folder / name, models):
                shutil.rmtree(folder / name)
        for name in ("current", ".current.new", f"{MARKER}.new"):
            path = folder / name
            if path.is_symlink() or path.is_file():
                path.unlink()
        for path in [folder / "downloads", *folder.glob(".*.partial")]:
            if path.is_dir() and not path.is_symlink() and not holds(path, models):
                shutil.rmtree(path)
        (folder / MARKER).unlink(missing_ok=True)
        (folder / LEGACY_MARKER).unlink(missing_ok=True)
        try:
            folder.rmdir()                       # only when nothing else is left
        except OSError:
            pass

    def unconfigure(self):
        """Undo configure() (LM Studio: its desktop entry)."""


def _repair_snapshot(root: Path) -> str | None:
    """Fingerprint a displaced program tree using metadata only, without following links."""
    digest = hashlib.sha256()
    pending = [root]
    device = root.lstat().st_dev
    count = 0
    while pending:
        path = pending.pop()
        info = path.lstat()
        if info.st_dev != device or info.st_uid != os.getuid():
            return None
        if stat.S_ISDIR(info.st_mode):
            if info.st_mode & 0o022 or path.is_mount():
                return None
            children = []
            with os.scandir(path) as entries:
                for entry in entries:
                    count += 1
                    if count > 100_000:
                        return None
                    children.append(Path(entry.path))
            pending.extend(sorted(children))
        elif path == root or not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            return None
        digest.update(os.fsencode(path.relative_to(root)) + b"\0")
        digest.update(f"{info.st_dev}:{info.st_ino}:{info.st_mode}:{info.st_size}:{info.st_ctime_ns}\n".encode())
    return digest.hexdigest()


def holds(path: Path, models: Path | None) -> bool:
    """`path` is the model folder or one that contains it (both resolved: links count)."""
    if models is None:
        return False
    try:
        inside, model = path.resolve(), models.resolve()
    except OSError:
        return True                  # unsure: keep it
    return inside == model or model.is_relative_to(inside)


def flatten(folder: Path):
    """An archive with one top folder (llama-b11658/…): its content moves up."""
    entries = [p for p in folder.iterdir()]
    if len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink():
        inner = entries[0]
        temp = folder / f".{inner.name}.flatten"
        os.replace(inner, temp)
        for child in temp.iterdir():
            os.replace(child, folder / child.name)
        temp.rmdir()


def _verify_tree_links(root: Path):
    """Ensure every symlink under `root` is relative and stays inside `root` after resolution."""
    resolved_root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            entry = base / name
            if entry.is_symlink():
                target = os.readlink(entry)
                if os.path.isabs(target):
                    raise RuntimeError("archive symlink points outside the install folder")
                resolved = (base / target).resolve()
                try:
                    resolved.relative_to(resolved_root)
                except ValueError:
                    raise RuntimeError("archive symlink escapes the install folder") from None


def _merge_tree(src: Path, dst: Path):
    """Move entries from `src` into `dst`, merging real directories without following symlinks."""
    for child in list(src.iterdir()):
        target = dst / child.name
        if child.is_dir() and not child.is_symlink():
            if target.exists() or target.is_symlink():
                if not target.is_dir() or target.is_symlink():
                    raise RuntimeError(f"archive conflict at {child.name}")
                _merge_tree(child, target)
                child.rmdir()
            else:
                os.replace(child, target)
        else:
            if (target.exists() or target.is_symlink()) and target.is_dir() and not target.is_symlink():
                raise RuntimeError(f"archive conflict at {child.name}")
            os.replace(child, target)


class Ollama(Installer):
    key, name, command, service = "ollama", "Ollama", "ollama", "ollama"
    bin_rel = "bin/ollama"
    env_file = HOME / ".config/ollama/server.env"
    address = "127.0.0.1:11434"

    def latest(self, gpu: Gpu, build: str = "") -> Release:
        """The release pinned in release_pins.py; nothing is chosen at run time."""
        tag, files = release_pins.github_files("ollama", "rocm" if gpu.vendor == "amd" else "")
        return Release(tag, [(n, u, sz) for n, u, sz, _d in files], {n: d for n, _u, _sz, d in files})

    def models_folder(self) -> str:
        return read_env(self.env_file).get("OLLAMA_MODELS", "")

    def set_models_folder_value(self, models: Path):
        self.set_env("OLLAMA_MODELS", str(models))

    def env_text(self, models: Path | None, gpu: Gpu) -> str:
        lines = ["# Written by AI Agents Map. Change the model folder there (right-click Ollama).",
                 f"OLLAMA_HOST={self.address}", f"OLLAMA_MODELS={models}",
                 # One model at a time; the app raises it when agents use different models.
                 "OLLAMA_MAX_LOADED_MODELS=1"]
        if gpu.vendor == "amd" and gpu.index is not None:
            lines += ["# Only the card with the most video memory (not the integrated one).",
                      f"HIP_VISIBLE_DEVICES={gpu.index}", f"ROCR_VISIBLE_DEVICES={gpu.index}"]
        if gpu.vendor == "nvidia" and gpu.index is not None:
            lines.append(f"CUDA_VISIBLE_DEVICES={gpu.index}")
        return "\n".join(lines) + "\n"

    def unit_text(self, models: Path | None = None) -> str:
        return f"""[Unit]
Description=Ollama (installed by AI Agents Map)
After=network.target

[Service]
Type=exec
EnvironmentFile={self.env_file}
ExecStart={unit_path(BIN_DIR / self.command)} serve
Restart=on-failure
RestartSec=3
# Stopping also ends the model runners, so no video memory stays taken.
KillMode=control-group

[Install]
WantedBy=default.target
"""


# llama-server's router stops at once when its model folder is missing; with Restart=on-failure it
# would be started again every 3 s forever. The folder is made (one level only: a missing disk or
# parent stays an error; no folder set: nothing to make) before each start, and a failing start
# stops after 5 tries in 120 s. Maprisma writes exactly the same three lines (its own code), and
# both count any ExecStartPre= naming LLAMA_ARG_MODELS_DIR as there, so neither changes the other's.
# "$$" is systemd's literal "$": the shell reads the variable from the EnvironmentFile.
LLAMA_START_PRE = ("ExecStartPre=/bin/sh -c 'test -z \"$$LLAMA_ARG_MODELS_DIR\" || test -d \"$$LLAMA_ARG_MODELS_DIR\" "
                   "|| mkdir -- \"$$LLAMA_ARG_MODELS_DIR\"'")
LLAMA_START_LIMITS = ("StartLimitIntervalSec=120", "StartLimitBurst=5")
# Units of ours (the same rule as Maprisma): "(installed by …)" in the Description, or the old
# connected unit (EnvironmentFile=%h/…) that AI Agents Map wrote for an existing llama.cpp.
_UNIT_OWNERS = re.compile(r"^Description=(?:.*\(installed by (?:Maprisma|Asterism|AI Agents Map)\)"
                          r"|AI Agents Map connected local AI: llama\.cpp\r?$)", re.MULTILINE)
_LIMIT_KEYS = {"StartLimitIntervalSec": ("StartLimitIntervalSec", "StartLimitInterval"),
               "StartLimitBurst": ("StartLimitBurst",)}      # any of them anywhere: that limit is set
_HAS_START_PRE = re.compile(r"^\s*ExecStartPre\s*=.*LLAMA_ARG_MODELS_DIR", re.MULTILINE)


def guard_llama_unit_text(text: str) -> str:
    """The unit with LLAMA_START_PRE in [Service] (before its first ExecStart=) and the start limits
    in [Unit], each only when missing: any ExecStartPre= that names LLAMA_ARG_MODELS_DIR counts as
    there, and a StartLimit key the unit already sets keeps its value. Without a [Unit] section one
    is added after the leading comment and blank lines (the owner line stays the first line). Every
    other line stays as it is; the file's line endings (LF or CRLF) are kept."""
    crlf = "\r\n" in text
    end_of = "\r" if crlf else ""
    lines = text.split("\n")

    def bare(line: str) -> str:
        return line.rstrip("\r").strip()

    def insert(at: int, new: list):
        """Lines in at `at`; at the end of a file without a last line break the last line gets
        the break and the inserted lines end without one (no mixed endings, no stray CR)."""
        if at >= len(lines) and lines and lines[-1]:
            lines[-1] += end_of
            new = [*new[:-1], new[-1][:-1] if end_of else new[-1]]
        lines[at:at] = new

    def section(name: str) -> tuple[int, int] | None:
        start = None
        in_cont = False
        for i, line in enumerate(lines):
            stripped = bare(line)
            if stripped.startswith(("#", ";")):
                continue
            if not in_cont and stripped == f"[{name}]":
                start = i
                break
            in_cont = line.rstrip("\r").endswith("\\")
        if start is None:
            return None
        end = len(lines)
        in_cont = False
        for i in range(start + 1, len(lines)):
            stripped = bare(lines[i])
            if stripped.startswith(("#", ";")):
                continue
            if not in_cont and stripped.startswith("["):
                end = i
                break
            in_cont = lines[i].rstrip("\r").endswith("\\")
        while end > start + 1 and not bare(lines[end - 1]):
            end -= 1                         # after its last line, before the blank line(s)
        return start, end

    def logical_directives() -> list[tuple[str, str]]:
        """Return (section, logical_line) pairs, joining backslash continuations and ignoring
        comment lines inside continuations."""
        out: list[tuple[str, str]] = []
        sec = ""
        buf = ""
        in_cont = False
        for raw_line in lines:
            stripped = bare(raw_line)
            if stripped.startswith(("#", ";")):
                continue
            if not in_cont:
                if not stripped:
                    continue
                if stripped.startswith("[") and stripped.endswith("]"):
                    sec = stripped[1:-1].strip()
                    continue
                buf = raw_line.rstrip("\r")
            else:
                buf += " " + raw_line.rstrip("\r")
            if raw_line.rstrip("\r").endswith("\\"):
                buf = buf[:-1]
                in_cont = True
            else:
                out.append((sec, buf))
                buf = ""
                in_cont = False
        if buf:
            out.append((sec, buf))
        return out

    directives = logical_directives()
    has_start_pre = any(_HAS_START_PRE.match(d) for _sec, d in directives)

    found = section("Service")
    if found is not None and not has_start_pre:
        start, end = found
        first = end
        in_continuation = False
        for i in range(start + 1, end):
            stripped = bare(lines[i])
            if stripped.startswith(("#", ";")):
                continue
            if not in_continuation and re.match(r"\s*ExecStart\s*=", lines[i]):
                first = i
                break
            in_continuation = lines[i].rstrip("\r").endswith("\\")
        insert(first, [LLAMA_START_PRE + end_of])
    directives = logical_directives()
    missing = [line + end_of for line in LLAMA_START_LIMITS
               if not any(re.match(rf"^\s*{key}\s*=", d)
                          for key in _LIMIT_KEYS[line.split("=")[0]]
                          for _sec, d in directives)]
    if missing:
        found = section("Unit")
        if found is None:
            at = 0
            while at < len(lines) - 1 and (not bare(lines[at]) or bare(lines[at])[0] in "#;"):
                at += 1
            lines[at:at] = ["[Unit]" + end_of, *missing, end_of]
        else:
            insert(found[1], missing)
    return "\n".join(lines)


def _only_added(old: str, new: str) -> bool:
    """Whether `new` is `old` with only guard lines (and a new [Unit] header, a blank line) added."""
    allowed = {LLAMA_START_PRE, *LLAMA_START_LIMITS, "[Unit]", ""}
    old_lines, rest = old.split("\n"), []
    i = 0
    for line in new.split("\n"):
        # the old last line without a line break may have got its CR (guard_llama_unit_text)
        if i < len(old_lines) and (line == old_lines[i] or i == len(old_lines) - 1 and old_lines[i]
                                   and line == old_lines[i] + "\r" and "\r\n" in old):
            i += 1
        else:
            rest.append(line)
    return i == len(old_lines) and all(line.rstrip("\r") in allowed for line in rest)


@contextmanager
def _open_existing_parent(path: Path):
    """Pin an existing trusted parent chain without following symlinks or creating directories."""
    resolved = ai_core._resolve_private_parent(Path(os.path.abspath(path)).parent)
    parent = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        ai_core._trusted_private_directory(parent)
        for part in resolved.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
            os.close(parent)
            parent = child
            ai_core._trusted_private_directory(parent)
        yield parent
    finally:
        os.close(parent)


def _read_regular_in_dir(dir_fd: int, name: str, limit: int = 256 * 1024) -> tuple[bytes, str, os.stat_result] | None:
    """Open `name` in `dir_fd` without following symlinks, verify owner and regular file,
    and read up to `limit` bytes from the same descriptor."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > limit:
            return None
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(limit + 1)
        if len(raw) > limit:
            return None
        return raw, raw.decode("utf-8"), info
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    finally:
        os.close(fd)


def _same_file_snapshot(info1: os.stat_result, raw1: bytes, info2: os.stat_result, raw2: bytes) -> bool:
    return (raw1 == raw2
            and (info1.st_dev, info1.st_ino, info1.st_size, info1.st_mtime_ns, stat.S_IMODE(info1.st_mode))
            == (info2.st_dev, info2.st_ino, info2.st_size, info2.st_mtime_ns, stat.S_IMODE(info2.st_mode)))


_LIBC = ctypes.CDLL(None, use_errno=True)
_RENAME_EXCHANGE = 2


def _rename_exchange(dir_fd: int, first: str, second: str) -> bool:
    """Atomically exchange two entries in `dir_fd` via renameat2(RENAME_EXCHANGE).
    Returns False if the OS/filesystem does not support RENAME_EXCHANGE."""
    fn = getattr(_LIBC, "renameat2", None)
    if fn is None:
        return False
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    ctypes.set_errno(0)
    rc = fn(dir_fd, os.fsencode(first), dir_fd, os.fsencode(second), _RENAME_EXCHANGE)
    if rc == 0:
        return True
    err = ctypes.get_errno()
    if err in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
        return False
    raise OSError(err, os.strerror(err))


class MigrationRecoveryError(RuntimeError):
    """Raised when a race occurred during atomic exchange and the live unit may have changed."""


def _replace_unit_checked(parent: int, name: str, text: str, mode: int,
                          orig_info: os.stat_result, orig_raw: bytes) -> str:
    """Write `text` atomically in `parent`, keeping systemd specifiers, tabs, CRLF and mode.
    Requires renameat2(RENAME_EXCHANGE) so the actually displaced file is verified against
    `(orig_info, orig_raw)`. If a concurrent edit raced the replacement boundary, attempts a
    verified rollback without ever unlinking a user edit (retaining a recovery file if rollback
    cannot be verified). Returns a non-empty warning string only for post-commit cleanup/fsync."""
    new_bytes = text.encode("utf-8")
    tmp = f".{name}-{secrets.token_hex(16)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
    scratch_at_tmp = True
    post_warnings = []
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(new_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        current = _read_regular_in_dir(parent, name)
        if current is None or not _same_file_snapshot(orig_info, orig_raw, current[2], current[0]):
            raise RuntimeError("Service file changed during migration; review again")
        if not _rename_exchange(parent, tmp, name):
            raise RuntimeError("Filesystem does not support safe atomic exchange for unit migration")
        # Exchange succeeded: `tmp` now holds the displaced file, NOT our scratch file.
        scratch_at_tmp = False
        displaced = _read_regular_in_dir(parent, tmp)
        if displaced is None or not _same_file_snapshot(orig_info, orig_raw, displaced[2], displaced[0]):
            # Concurrent edit landed right before the exchange: roll back without losing any edit.
            try:
                rolled_back = _rename_exchange(parent, tmp, name)
            except OSError:
                rolled_back = False
            if rolled_back:
                after_rb = _read_regular_in_dir(parent, tmp)
                if after_rb is not None and after_rb[0] == new_bytes:
                    try:
                        os.unlink(tmp, dir_fd=parent)
                    except OSError:
                        pass
                    raise RuntimeError("Service file changed during migration; review again")
                raise MigrationRecoveryError(
                    f"Service file changed during migration; both versions kept (recovery file: {tmp})"
                )
            raise MigrationRecoveryError(
                f"Service file changed during migration; live unit may have changed and displaced file is kept at {tmp}"
            )
        # Verified exchange committed: any cleanup or fsync failure below is post-commit only.
        try:
            os.unlink(tmp, dir_fd=parent)
        except OSError as error:
            post_warnings.append(str(error))
    finally:
        if scratch_at_tmp:
            try:
                os.unlink(tmp, dir_fd=parent)
            except FileNotFoundError:
                pass
    try:
        os.fsync(parent)
    except OSError as error:
        post_warnings.append(str(error))
    return "; ".join(post_warnings)


def llama_unit_migration_plan(path: Path | None = None) -> tuple[Path, str, str] | None:
    """Read-only check: return (path, old_text, new_text) when an existing llama-server unit owned
    by AI Agents Map, Asterism or Maprisma is missing guard lines; else None. Never writes or
    reloads systemd."""
    path = Path(path) if path is not None else UNIT_DIR / "llama-server.service"
    try:
        with _open_existing_parent(path) as parent:
            found = _read_regular_in_dir(parent, path.name)
    except OSError:
        return None
    if found is None:
        return None
    _raw, text, _info = found
    if not _UNIT_OWNERS.search(text):
        return None
    new = guard_llama_unit_text(text)
    if new == text or not _only_added(text, new):
        return None
    return path, text, new


def _migrate_llama_unit_impl(path: Path | None = None, *, expected_old: str | None = None,
                             snapshot: tuple[os.stat_result, bytes] | None = None) -> tuple[bool, str]:
    """Perform the checked replacement and systemd daemon-reload.
    Returns (changed, post_commit_error). Raises only before the replacement commits."""
    path = Path(path) if path is not None else UNIT_DIR / "llama-server.service"
    try:
        with _open_existing_parent(path) as parent:
            found = _read_regular_in_dir(parent, path.name)
            if found is None:
                if expected_old is not None or snapshot is not None:
                    raise RuntimeError("Service file changed in the meantime; review again")
                return False, ""
            raw1, text, info1 = found
            if expected_old is not None and text != expected_old:
                raise RuntimeError("Service file changed in the meantime; review again")
            if snapshot is not None and not _same_file_snapshot(snapshot[0], snapshot[1], info1, raw1):
                raise RuntimeError("Service file changed in the meantime; review again")
            if not _UNIT_OWNERS.search(text):
                return False, ""
            new = guard_llama_unit_text(text)
            if new == text or not _only_added(text, new):
                return False, ""
            post_err = _replace_unit_checked(parent, path.name, new, stat.S_IMODE(info1.st_mode) or 0o644, info1, raw1)
    except RuntimeError:
        raise
    except OSError:
        if expected_old is not None or snapshot is not None:
            raise
        return False, ""
    if path.parent == UNIT_DIR:
        try:
            ok, why = _systemctl("daemon-reload")
            if not ok:
                post_err = "; ".join(p for p in (post_err, why or "systemctl daemon-reload failed") if p)
        except Exception as error:            # noqa: BLE001 — write already committed; never discard backup
            post_err = "; ".join(p for p in (post_err, str(error)) if p)
    return True, post_err


def migrate_llama_unit(path: Path | None = None, *, expected_old: str | None = None) -> bool:
    """Explicitly add the missing guard lines (guard_llama_unit_text) to an existing llama-server
    unit that AI Agents Map, Asterism or Maprisma installed (its Description says so); anyone
    else's unit, a link or an unreadable file stays as it is. Nothing else in it changes; drop-ins
    keep working. Refuses to overwrite if the file changed since `expected_old` or during
    migration. True when it was changed (systemd then reloads it)."""
    changed, _post_err = _migrate_llama_unit_impl(path, expected_old=expected_old)
    return changed


def apply_llama_unit_migration(expected_old: str, path: Path | None = None,
                               backup_root: Path | None = None, *, rules=None) -> tuple[Path, str]:
    """Confirmed UI apply: verify provider update rule, create a connect-compatible Undo backup
    (preserving original mode from one validated snapshot), run checked migration, and reload
    systemd. Removes the unused backup only on pre-commit failure; keeps the backup and returns
    (backup_folder, post_commit_error) once committed."""
    import connect
    import provider_config
    provider_config.require_allowed(LlamaCpp.key, rules)
    target = Path(path) if path is not None else UNIT_DIR / "llama-server.service"
    try:
        with _open_existing_parent(target) as parent:
            found = _read_regular_in_dir(parent, target.name)
    except OSError as error:
        raise RuntimeError("Service file changed in the meantime; review again") from error
    if found is None:
        raise RuntimeError("Service file changed in the meantime; review again")
    raw, text, info = found
    if text != expected_old:
        raise RuntimeError("Service file changed in the meantime; review again")
    if not _UNIT_OWNERS.search(text):
        raise RuntimeError("Service file is not managed by AI Agents Map")
    new = guard_llama_unit_text(text)
    if new == text or not _only_added(text, new):
        raise RuntimeError("Nothing to update in the service file")
    mode = stat.S_IMODE(info.st_mode) or 0o644
    root = backup_root or connect.BACKUP_ROOT
    folder = root / dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    with connect._write_parent(folder / "manifest.json"):
        pass
    copy = folder / f"0-{target.name}"
    for dest, payload in (
        (copy, raw),
        (folder / "manifest.json", json.dumps({
            "files": [{"path": str(target), "copy": copy.name, "written": new, "mode": mode}],
            "undo_commands": [],
            "links": {"added": [], "removed": []},
            "created": {"added": [], "dirs": []},
            "retired": [],
        }).encode("utf-8")),
    ):
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    try:
        changed, post_err = _migrate_llama_unit_impl(target, expected_old=expected_old, snapshot=(info, raw))
        if not changed:
            raise RuntimeError("Service file changed in the meantime; review again")
    except MigrationRecoveryError:
        raise                                 # live unit may have changed: keep backup for recovery
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder, post_err


def undo_llama_unit_migration(backup: Path, *, rules=None) -> tuple[bool, str]:
    """Checked Undo for a llama-server unit migration: verifies provider update rule and uses
    `_replace_unit_checked` so a concurrent edit made during Undo is never overwritten.
    Returns (restored, post_commit_error)."""
    import provider_config
    provider_config.require_allowed(LlamaCpp.key, rules)
    manifest = json.loads((backup / "manifest.json").read_bytes().decode("utf-8"))
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not files or len(files) != 1:
        raise ValueError("Invalid migration backup")
    item = files[0]
    target = Path(item["path"])
    copy_name = item.get("copy")
    written = item.get("written")
    if not copy_name or written is None:
        raise ValueError("Invalid migration backup")
    old_text = (backup / copy_name).read_bytes().decode("utf-8")
    orig_mode = item.get("mode")
    undo_limit = 256 * 1024 + 4096            # headroom for added guard lines on units near 256 KiB
    with _open_existing_parent(target) as parent:
        found = _read_regular_in_dir(parent, target.name, limit=undo_limit)
        if found is None or found[1] != written:
            return False, ""
        raw1, _text1, info1 = found
        if isinstance(orig_mode, int) and stat.S_IMODE(info1.st_mode) != (orig_mode & 0o777):
            return False, ""
        mode = (orig_mode & 0o777) if isinstance(orig_mode, int) else (stat.S_IMODE(info1.st_mode) or 0o644)
        post_err = _replace_unit_checked(parent, target.name, old_text, mode, info1, raw1)
    if target.parent == UNIT_DIR:
        try:
            ok, why = _systemctl("daemon-reload")
            if not ok:
                post_err = "; ".join(p for p in (post_err, why or "systemctl daemon-reload failed") if p)
        except Exception as error:            # noqa: BLE001
            post_err = "; ".join(p for p in (post_err, str(error)) if p)
    return True, post_err


class LlamaCpp(Installer):
    """The official llama.cpp builds as a model router: llama-server serves
    every GGUF in the model folder and loads one on demand; per-model settings
    come from ~/.config/llama.cpp/models.ini (the context size, see context_ctl)."""
    key, name, command, service = "llamacpp", "llama.cpp", "llama-server", "llama-server"
    bin_rel = "llama-server"
    env_file = HOME / ".config/llama.cpp/server.env"
    address = "127.0.0.1:8080"
    builds = (("vulkan", "Vulkan"), ("rocm", "ROCm"), ("cuda", "CUDA"), ("cpu", "CPU"))

    def default_build(self, gpu: Gpu) -> str:
        if gpu.vendor == "nvidia":
            return "cuda"
        if gpu.vendor == "amd":
            # The ROCm build needs ROCm installed; Vulkan runs on the graphics driver alone.
            return "rocm" if Path("/opt/rocm/lib/libamdhip64.so").exists() else "vulkan"
        return "cpu"

    def latest(self, gpu: Gpu, build: str = "") -> Release:
        """The release pinned in release_pins.py; nothing is chosen at run time."""
        build = build or self.default_build(gpu)
        tag, files = release_pins.github_files("llamacpp", build)
        return Release(f"{tag}-{build}", [(n, u, sz) for n, u, sz, _d in files], {n: d for n, _u, _sz, d in files})

    def unpack(self, archive: Path, folder: Path):
        """Each archive has its own top folder (llama-b11706/, cudart-llama-b11706-…/):
        flattened one at a time in a private staging dir outside `folder`, with
        post-flatten symlink checks, so the CUDA runtime lands beside llama-server."""
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".unpack-") as tmp:
            stage = Path(tmp)
            extract(archive, stage)
            flatten(stage)
            _verify_tree_links(stage)
            _merge_tree(stage, folder)
        _verify_tree_links(folder)

    def models_folder(self) -> str:
        return read_env(self.env_file).get("LLAMA_ARG_MODELS_DIR", "")

    def set_models_folder_value(self, models: Path):
        self.set_env("LLAMA_ARG_MODELS_DIR", str(models))

    def env_text(self, models: Path | None, gpu: Gpu) -> str:
        host, _sep, port = self.address.rpartition(":")
        lines = ["# Written by AI Agents Map. Change the model folder there (right-click llama.cpp).",
                 f"LLAMA_ARG_MODELS_DIR={models}", f"LLAMA_ARG_HOST={host}", f"LLAMA_ARG_PORT={port}",
                 "LLAMA_ARG_MODELS_MAX=1"]
        if gpu.vendor == "amd" and gpu.index is not None:
            lines += [f"HIP_VISIBLE_DEVICES={gpu.index}", f"GGML_VK_VISIBLE_DEVICES={gpu.index}"]
        if gpu.vendor == "nvidia" and gpu.index is not None:
            lines.append(f"CUDA_VISIBLE_DEVICES={gpu.index}")
        return "\n".join(lines) + "\n"

    def unit_text(self, models: Path | None = None) -> str:
        preset = HOME / ".config/llama.cpp/models.ini"
        return f"""[Unit]
Description=llama.cpp model router (installed by AI Agents Map)
After=network.target
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=exec
EnvironmentFile={self.env_file}
{LLAMA_START_PRE}
# Every GGUF in the model folder; how many are loaded at once is LLAMA_ARG_MODELS_MAX in the
# env file (the app raises it when agents use different models); per-model settings in models.ini.
ExecStart={unit_path(BIN_DIR / self.command)} --models-preset {unit_path(preset)} --gpu-layers all --flash-attn on
Restart=on-failure
RestartSec=3
KillMode=control-group

[Install]
WantedBy=default.target
"""

    def configure(self, models: Path | None):
        preset = HOME / ".config/llama.cpp/models.ini"
        if not preset.exists():
            _write(preset, "version = 1\n\n; Settings for every model; a [model name] section overrides them.\n"
                           "[*]\nctx-size = 8192\n", 0o644)


class LmStudio(Installer):
    """LM Studio publishes no checksum or signature for its AppImage, so it is
    not installed or updated from here (lmstudio.ai). Kept for a copy installed
    by an earlier version: its model folder, desktop entry and Uninstall."""
    key, name, command, service = "lmstudio", "LM Studio", "lm-studio", ""
    bin_rel = "squashfs-root/AppRun"
    has_service = False
    can_install = False
    site = "https://lmstudio.ai/download"
    settings = HOME / ".lmstudio/settings.json"
    desktop = HOME / ".local/share/applications/lm-studio-ai-agents-map.desktop"

    def models_folder(self) -> str:
        try:
            value = json.loads(ai_core.read_head(self.settings, 2_000_000)).get("downloadsFolder", "")
        except (OSError, ValueError, AttributeError):
            value = ""
        return value if isinstance(value, str) else ""

    def set_models_folder_value(self, models: Path):
        try:
            data = json.loads(ai_core.read_whole(self.settings, 2_000_000))
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError):          # too large or not JSON: never written over with less
            raise RuntimeError("LM Studio's settings.json cannot be read; set the folder in LM Studio")
        if not isinstance(data, dict):
            data = {}
        data["downloadsFolder"] = str(models)
        _write(self.settings, json.dumps(data, indent=2) + "\n", 0o644)

    def configure(self, models: Path | None):
        assert models is not None          # uses_models: install() passes its folder
        self.set_models_folder_value(models)
        icon = next(iter(sorted((self.installed_folder() or HOME).glob("current/squashfs-root/*.png"))), None)
        _write(self.desktop, f"""[Desktop Entry]
Type=Application
Name=LM Studio
Comment=Run local LLMs (installed by AI Agents Map)
Exec={BIN_DIR / self.command} %U
Icon={icon or "lm-studio"}
Categories=Development;
Terminal=false
""")

    def unconfigure(self):
        self.desktop.unlink(missing_ok=True)


class Vllm(Installer):
    """vLLM in its own Python environment (uv), for NVIDIA cards. On AMD, vLLM
    needs ROCm builds that ship as containers; that is not offered here."""
    key, name, command, service = "vllm", "vLLM", "vllm", "vllm"
    bin_rel = "venv/bin/vllm"
    env_file = HOME / ".config/vllm/server.env"
    address = "127.0.0.1:8000"

    # pip resolves vLLM's dependencies (torch, CUDA wheels) at install time without a hash
    # lock, so the files are not a reviewed set: not installed or updated from here.
    can_install = False

    def latest(self, gpu: Gpu, build: str = "") -> Release:
        raise RuntimeError(f"{self.name} is not installed or updated from here; use its own installer")

    def install(self, folder: Path, models: Path | None, start_at_login: bool, start_now: bool, gpu: Gpu,
                release: Release, progress, cancelled):
        uv = shutil.which("uv")
        if not uv:
            raise RuntimeError("needs uv (pacman -S uv)")
        self.check_own_files()
        self.claim(folder, models)
        self.check_room(folder, models, release.version)
        partial = folder / f".{release.version}.partial"
        self.make_room(folder, partial, models)
        progress(0.05, "python environment")
        for argv in ([uv, "venv", str(partial / "venv"), "--python", "3.12"],
                     [uv, "pip", "install", "--python", str(partial / "venv/bin/python"), f"vllm=={release.version[1:]}"]):
            if cancelled():
                raise Cancelled()
            progress(0.1 if "venv" in argv[1] else 0.3, " ".join(argv[1:3]))
            out, ok = ai_core.read_bounded_output(argv, max_bytes=1024 * 1024, timeout=3600, merge_stderr=True)
            if not ok:
                raise RuntimeError(out.decode("utf-8", "replace").strip()[-300:] or "pip failed")
        version_dir = folder / release.version
        self.make_room(folder, version_dir, models)
        os.replace(partial, version_dir)
        self.switch(folder, release.version)
        models.mkdir(parents=True, exist_ok=True)
        self.write_own(self.env_file, f"HF_HOME={models}\nVLLM_MODEL=\n", 0o600)
        self.write_own(self.unit_file(), self.unit_text(models))
        _systemctl("daemon-reload")
        _systemctl("enable" if start_at_login else "disable", f"{self.service}.service")

    def models_folder(self) -> str:
        return read_env(self.env_file).get("HF_HOME", "")

    def set_models_folder_value(self, models: Path):
        self.set_env("HF_HOME", str(models))

    def unit_text(self, models: Path | None = None) -> str:
        host, _sep, port = self.address.rpartition(":")
        return f"""[Unit]
Description=vLLM (installed by AI Agents Map)
After=network.target

[Service]
Type=exec
EnvironmentFile={self.env_file}
# Serves the model named in VLLM_MODEL (a Hugging Face id).
ExecStart={unit_path(BIN_DIR / self.command)} serve ${{VLLM_MODEL}} --host {host} --port {port}
Restart=on-failure
KillMode=control-group

[Install]
WantedBy=default.target
"""


class KoboldCpp(Installer):
    """KoboldCpp's single-file Linux build as a model router: --admin with
    --routermode serves every .kcpps in ~/.config/koboldcpp/models (one per
    GGUF of the model folder, kobold_ctl.sync) and loads one on request."""
    key, name, command, service = "koboldcpp", "KoboldCpp", "koboldcpp", "koboldcpp"
    bin_rel = "koboldcpp"
    env_file = HOME / ".config/koboldcpp/server.env"
    address = "127.0.0.1:5001"
    builds = (("vulkan", "Vulkan"), ("cuda", "CUDA"), ("cpu", "CPU"))
    login_default = True         # stays up between agents (see provider_watch.STAYS_UP)
    ASSETS = {"vulkan": "koboldcpp-linux-x64-nocuda", "cuda": "koboldcpp-linux-x64", "cpu": "koboldcpp-linux-x64-nocuda"}

    def default_build(self, gpu: Gpu) -> str:
        return "cuda" if gpu.vendor == "nvidia" else "vulkan" if gpu.vendor == "amd" else "cpu"

    def latest(self, gpu: Gpu, build: str = "") -> Release:
        """The release pinned in release_pins.py; nothing is chosen at run time."""
        build = build or self.default_build(gpu)
        tag, files = release_pins.github_files("koboldcpp", build)
        return Release(f"{tag}-{build}", [(n, u, sz) for n, u, sz, _d in files], {n: d for n, _u, _sz, d in files})

    def unpack(self, archive: Path, folder: Path):
        """One program file: copied in as `koboldcpp`, made executable."""
        target = folder / self.bin_rel
        shutil.copyfile(archive, target)
        target.chmod(0o755)

    def build_of(self) -> str:
        build = read_env(self.env_file).get("KOBOLDCPP_BUILD", "")
        return build if build in self.ASSETS else "vulkan"

    def models_folder(self) -> str:
        return read_env(self.env_file).get("KOBOLDCPP_MODELS", "")

    def set_models_folder_value(self, models: Path):
        self.set_env("KOBOLDCPP_MODELS", str(models))
        self.sync(models)

    def env_text(self, models: Path | None, gpu: Gpu) -> str:
        build = self.default_build(gpu)
        version = self.current_version()
        build = version.rsplit("-", 1)[-1] if version.rsplit("-", 1)[-1] in self.ASSETS else build
        lines = ["# Written by AI Agents Map. Change the model folder there (right-click KoboldCpp).",
                 f"KOBOLDCPP_MODELS={models}", f"KOBOLDCPP_BUILD={build}"]
        if gpu.vendor == "nvidia" and gpu.index is not None:
            lines.append(f"CUDA_VISIBLE_DEVICES={gpu.index}")
        return "\n".join(lines) + "\n"

    def unit_text(self, models: Path | None = None) -> str:
        import inventory
        host, _sep, port = self.address.rpartition(":")
        build = self.build_of()
        gpu_flag = {"cuda": "--usecuda", "vulkan": "--usevulkan", "cpu": "--usecpu"}[build]
        return f"""[Unit]
Description=KoboldCpp model router (installed by AI Agents Map)
After=network.target

[Service]
Type=exec
EnvironmentFile={self.env_file}
# Router mode: every .kcpps in {inventory.KOBOLD_CONFIGS} is a model, loaded on request.
ExecStart={unit_path(BIN_DIR / self.command)} --skiplauncher --nomodel --admin --admindir {unit_path(inventory.KOBOLD_CONFIGS)} --routermode --host {host} --port {port} {gpu_flag} --quiet
Restart=on-failure
RestartSec=3
# Stopping ends the model process too, so no video memory stays taken.
KillMode=control-group

[Install]
WantedBy=default.target
"""

    def sync(self, models: Path):
        import kobold_ctl
        check_env_value(str(models))
        kobold_ctl.sync(models, self.build_of(), lambda: detect_gpu().vram)

    def configure(self, models: Path | None):
        assert models is not None          # uses_models: install() passes its folder
        self.sync(models)

    def unconfigure(self):
        """The .kcpps files AI Agents Map made (the user's own stay)."""
        import inventory
        import kobold_ctl
        for path in inventory.KOBOLD_CONFIGS.glob("*.kcpps"):
            if kobold_ctl.read(path).get(kobold_ctl.MARK):
                path.unlink(missing_ok=True)
        for folder in (inventory.KOBOLD_CONFIGS, inventory.KOBOLD_CONFIGS.parent):
            try:
                folder.rmdir()             # only when empty
            except OSError:
                pass


class Strata(Installer):
    """Strata's terminal by its own installer (install.sh of one GitHub release): downloaded, its SHA-256
    checked against the release's, then run with sh. It unpacks the terminal into
    $XDG_DATA_HOME/strata/terminal/<version> (checksum and the release's signature checked by itself),
    points `current` there and links ~/.local/bin/strata. The app marks that terminal folder as its
    install, so Uninstall removes only the terminal and the link; Strata's engines, run configs and
    models (components/, install/, the model folders) stay."""
    key, name, command, service = "strata", "Strata", "strata", ""
    bin_rel = "bin/strata"
    has_service = False
    uses_models = False
    RELEASES = "https://api.github.com/repos/Niko1221/Strata/releases/latest"
    DOWNLOADS = "https://github.com/Niko1221/Strata/releases/download/"
    TAG_RE = re.compile(r"v\d{1,4}(?:\.\d{1,6}){1,3}")
    TIMEOUT = 1800

    @property
    def default_folder(self) -> Path:
        import provider_strata
        return provider_strata.data_dir() / "terminal"

    # Strata's install.sh downloads further files of its own choosing, so they are not a
    # reviewed set: not installed or updated from here.
    can_install = False

    def latest(self, gpu: Gpu, build: str = "") -> Release:
        raise RuntimeError(f"{self.name} is not installed or updated from here; use its own installer")

    def current_version_in(self, folder: Path) -> str:
        """Its `current` link is absolute (install.sh: ln -sfn <folder>/<version>): the version's name."""
        try:
            target = Path(os.readlink(folder / "current"))
        except OSError:
            return ""
        return target.name if target.parent in (folder, Path(".")) or target.parent == folder.resolve() else ""

    def current_version(self) -> str:
        folder = self.installed_folder()
        return self.current_version_in(folder) if folder else ""

    def versions(self, folder: Path) -> list[str]:
        """The marker's versions and the ones Strata's own update put beside them (each a folder with
        bin/strata and VERSION), oldest first."""
        if self.marker(folder) is None:
            return []
        listed = super().versions(folder)
        try:
            own = [p.name for p in folder.iterdir()
                   if NAME_RE.fullmatch(p.name) and not p.name.startswith(".") and p.name != "current"
                   and p.is_dir() and not p.is_symlink() and (p / self.bin_rel).is_file() and (p / "VERSION").is_file()]
        except OSError:
            own = []
        found = {name: folder / name for name in [*listed, *own]}
        return [n for n, p in sorted(found.items(), key=lambda item: item[1].stat().st_mtime)]

    def install(self, folder: Path, models: Path | None, start_at_login: bool, start_now: bool, gpu: Gpu,
                release: Release, progress, cancelled):
        import tempfile
        if folder != self.default_folder:
            raise RuntimeError(f"Strata installs into its own folder ({self.default_folder}); nothing was installed")
        if [name for name, _url, _size in release.assets] != ["install.sh"] or "install.sh" not in release.digests \
                or not self.TAG_RE.fullmatch(release.version):
            raise RuntimeError("install.sh: no SHA-256 checksum to check it against; nothing was installed")
        link = BIN_DIR / self.command
        if (link.exists() or link.is_symlink()) and self.installed_folder() != folder:
            raise RuntimeError(f"{link} belongs to another program or install; nothing was installed")
        if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            raise RuntimeError(f"{folder} is not a folder of its own; nothing was installed")
        check_trusted(folder)
        if folder.is_dir() and any(folder.iterdir()) and self.marker(folder) is None:
            raise RuntimeError(f"Strata is installed already in {folder}; update it with `~/.local/bin/strata update`")
        name, url, size = release.assets[0]
        with tempfile.TemporaryDirectory(prefix="ai-agents-map-strata-") as work:
            script = Path(work) / name
            progress(0.0, f"download {name}")
            download(url, script, size, progress, cancelled, 0, max(1, size), sha256=release.digests[name])
            if cancelled():
                raise Cancelled()
            progress(0.2, "install.sh")
            # Only this release's feed, and none of the user's STRATA_* settings (a test feed, other
            # folders): what was checked is what installs.
            env = {k: v for k, v in os.environ.items() if not k.startswith("STRATA_")}
            env["STRATA_FEED"] = f"{self.DOWNLOADS}{release.version}"
            verified = open_verified(script, release.digests[name])     # the checked bytes run
            try:
                out, ok = ai_core.read_bounded_output(["sh", str(verified)], max_bytes=256 * 1024,
                                                      timeout=self.TIMEOUT, merge_stderr=True, env=env)
            finally:
                os.close(verified.fd)
        if not ok:
            raise RuntimeError(out.decode("utf-8", "replace").strip()[-300:] or "install.sh failed")
        version = self.current_version_in(folder)
        try:
            ours = link.is_symlink() and link.resolve().is_relative_to(folder.resolve())
        except OSError:
            ours = False
        if not version or not ours:
            raise RuntimeError("install.sh finished, but its terminal or the strata link is missing")
        self.record_version(folder, version)
        progress(1.0, "done")


class Jan(Installer):
    """Jan's AppImage, unpacked (as LM Studio's), with a desktop entry and
    `jan-desktop` in ~/.local/bin. For agents, Jan's own engine
    (jan-llama-worker, a llama.cpp router) runs headless as jan.service on
    inventory.JAN_PORT and serves the models of Jan's data folder with Jan's
    per-model settings (router.preset.ini). Models are added in the Jan app."""
    key, name, command, service = "jan", "Jan", "jan-desktop", "jan"
    bin_rel = "squashfs-root/AppRun"
    worker_rel = "squashfs-root/usr/lib/Jan/resources/bin"
    desktop = HOME / ".local/share/applications/jan-ai-agents-map.desktop"

    def latest(self, gpu: Gpu, build: str = "") -> Release:
        """The release pinned in release_pins.py; nothing is chosen at run time."""
        tag, files = release_pins.github_files("jan", "")
        return Release(tag, [(n, u, sz) for n, u, sz, _d in files], {n: d for n, _u, _sz, d in files})

    def unpack(self, archive: Path, folder: Path):
        unpack_appimage(archive, folder)

    def models_folder(self) -> str:
        import inventory
        return str(inventory.jan_data_folder())

    def set_models_folder_value(self, models: Path):
        """Jan's data folder (models, threads, settings): only set before Jan has
        one; later Jan moves it itself (Settings › General › Data folder)."""
        import inventory
        settings = inventory.JAN_ROOT / "settings.json"
        try:
            data = json.loads(ai_core.read_whole(settings, 2_000_000))
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError):
            raise RuntimeError("Jan's settings.json cannot be read; change the folder in Jan")
        if not isinstance(data, dict):
            data = {}
        current = inventory.jan_data_folder()
        if data.get("data_folder") and Path(os.path.expanduser(str(data["data_folder"]))) != models \
                and any(current.glob("llamacpp/models/*")):
            raise RuntimeError("Jan has models in its data folder already; move it in Jan (Settings › General)")
        data["data_folder"] = str(models)
        _write(settings, json.dumps(data, indent=2) + "\n", 0o644)

    def unit_text(self, models: Path | None = None) -> str:
        import inventory
        bin_dir = (self.installed_folder() or self.default_folder) / "current" / self.worker_rel
        preset = inventory.jan_preset()
        worker, preset_arg = unit_path(bin_dir / "jan-llama-worker"), unit_path(preset)
        library = unit_path(f"LD_LIBRARY_PATH={bin_dir}")
        return f"""[Unit]
Description=Jan's engine for agents (installed by AI Agents Map)
After=network.target

[Service]
Type=exec
Environment={library}
# jan-llama-worker ends when its input closes (the Jan app's way to stop it):
# `sleep infinity` keeps it open; systemd stops both. The paths reach the shell
# as arguments ($0, $1), never as part of its script.
ExecStart=/bin/sh -c 'sleep infinity | exec "$0" --preset "$1" --port {inventory.JAN_PORT} --models-max 1' {worker} {preset_arg}
Restart=on-failure
RestartSec=3
KillMode=control-group

[Install]
WantedBy=default.target
"""

    def configure(self, models: Path | None):
        import jan_ctl
        assert models is not None          # uses_models: install() passes its folder
        self.set_models_folder_value(models)
        jan_ctl.ensure_preset()
        folder = self.installed_folder() or self.default_folder
        icon = next(iter(sorted(folder.glob("current/squashfs-root/*.png"))), None)
        _write(self.desktop, f"""[Desktop Entry]
Type=Application
Name=Jan
Comment=Chat with local LLMs (installed by AI Agents Map)
Exec={BIN_DIR / self.command} %U
Icon={icon or "jan"}
Categories=Development;
Terminal=false
""")

    def unconfigure(self):
        self.desktop.unlink(missing_ok=True)


class Bionic(Installer):
    """LM Studio Bionic, LM Studio's agent app. Like LM Studio it has no
    checksum or signature, so it is not installed or updated from here; kept
    for a copy installed by an earlier version (desktop entry, Uninstall)."""
    key, name, command, service = "bionic", "LM Studio Bionic", "bionic", ""
    bin_rel = "squashfs-root/AppRun"
    has_service = False
    uses_models = False
    can_install = False
    site = "https://lmstudio.ai"
    desktop = HOME / ".local/share/applications/bionic-ai-agents-map.desktop"

    def configure(self, models: Path | None):
        folder = self.installed_folder() or self.default_folder
        icon = next(iter(sorted(folder.glob("current/squashfs-root/*.png"))), None)
        _write(self.desktop, f"""[Desktop Entry]
Type=Application
Name=LM Studio Bionic
Comment=Agent for open models (installed by AI Agents Map)
Exec={BIN_DIR / self.command} %U
Icon={icon or "bionic"}
Categories=Development;
Terminal=false
""")

    def unconfigure(self):
        self.desktop.unlink(missing_ok=True)


class Dsh(Installer):
    """DeepSeek Harness from npm into a version folder (npm install --prefix,
    install scripts off: no package code runs while installing), `dsh` in
    ~/.local/bin. Needs Node.js (mise or the system's)."""
    key, name, command, service = "dsh", "DeepSeek Harness", "dsh", ""
    bin_rel = "node_modules/.bin/dsh"
    has_service = False
    uses_models = False
    PACKAGE = "@deepseek-ai/dsh"

    # npm resolves the package's dependency tree at install time without a lockfile,
    # so the files are not a reviewed set: not installed or updated from here.
    can_install = False

    def latest(self, gpu: Gpu, build: str = "") -> Release:
        raise RuntimeError(f"{self.name} is not installed or updated from here; use its own installer")

    def install(self, folder: Path, models: Path | None, start_at_login: bool, start_now: bool, gpu: Gpu,
                release: Release, progress, cancelled):
        npm = shutil.which("npm")
        if not npm:
            raise RuntimeError("needs Node.js with npm (mise use -g node)")
        self.claim(folder, models)
        self.check_room(folder, models, release.version)
        partial = folder / f".{release.version}.partial"
        self.make_room(folder, partial, models)
        partial.mkdir()
        (partial / "package.json").write_text('{"private": true}\n')
        progress(0.1, f"npm install {self.PACKAGE}@{release.version[1:]}")
        out, ok = ai_core.read_bounded_output(
            [npm, "install", "--prefix", str(partial), "--ignore-scripts", "--no-fund", "--no-audit", "--omit=dev",
             f"{self.PACKAGE}@{release.version[1:]}"], max_bytes=1024 * 1024, timeout=1800, merge_stderr=True)
        if cancelled():
            shutil.rmtree(partial, ignore_errors=True)
            raise Cancelled()
        if not ok or not (partial / self.bin_rel).exists():
            shutil.rmtree(partial, ignore_errors=True)
            raise RuntimeError(out.decode("utf-8", "replace").strip()[-300:] or "npm failed")
        check_unpacked_size(partial)
        version_dir = folder / release.version
        self.make_room(folder, version_dir, models)
        os.replace(partial, version_dir)
        self.switch(folder, release.version)
        progress(1.0, "done")


class Agy(Installer):
    """Google's Antigravity CLI (`agy`): the release Google's own install script would take, from
    its manifest (version, a tarball on storage.googleapis.com and its SHA-512), checked before
    anything is unpacked; the binary goes into a version folder, `agy` into ~/.local/bin. Google's
    script is not run (its last step only adds ~/.local/bin to shell profiles)."""
    key, name, command, service = "agy", "Antigravity CLI", "agy", ""
    bin_rel = "antigravity"
    has_service = False
    uses_models = False
    site = "https://antigravity.google"
    DOWNLOADS = "https://storage.googleapis.com/antigravity-public/antigravity-cli/"
    ARCHES = {"x86_64": "amd64", "aarch64": "arm64"}

    def latest(self, gpu: Gpu, build: str = "") -> Release:
        """The release pinned in release_pins.py (Google's file and its SHA-512); nothing is chosen at run time."""
        arch = self.ARCHES.get(os.uname().machine)
        if arch is None:
            raise RuntimeError(f"no Antigravity CLI for {os.uname().machine}")
        version, files = release_pins.AGY
        url, digest = files[arch]
        name = url.rsplit("/", 1)[-1]
        return Release(f"v{version}", [(name, url, 0)], {name: digest.split(":", 1)[1]})


class Mise(Installer):
    """mise, the tool most agents are installed with (`mise use -g <agent>`), for a PC that has none
    (the first-agent guide): its static (musl) Linux build from its GitHub release, the SHA-256 GitHub
    lists for the asset checked before anything is unpacked; `mise` into ~/.local/bin. Its install
    script (curl | sh) is not run. Agents it installs land in mise's own folders, where the app looks."""
    key, name, command, service = "mise", "mise", "mise", ""
    bin_rel = "bin/mise"
    has_service = False
    uses_models = False
    site = "https://mise.jdx.dev"
    ARCHES = {"x86_64": "x64", "aarch64": "arm64"}

    def latest(self, gpu: Gpu, build: str = "") -> Release:
        """The release pinned in release_pins.py; nothing is chosen at run time."""
        arch = self.ARCHES.get(os.uname().machine)
        if arch is None:
            raise RuntimeError(f"no mise build for {os.uname().machine}")
        tag, files = release_pins.github_files("mise", arch)
        return Release(tag, [(n, u, sz) for n, u, sz, _d in files], {n: d for n, _u, _sz, d in files})


# Tools the first-agent guide installs before an agent (not a local LLM, not an agent).
TOOL_INSTALLERS = {"mise": Mise()}


# --- installs described as data (harnesses.Download), for agents and local LLMs from add-ons ----------

_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_WORD = re.compile(r"[A-Za-z0-9@:/._=+,{}-]{1,300}")
_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_PLACEHOLDERS = ("{binary}", "{host}", "{port}", "{models}", "{folder}")


def check_download(spec) -> None:
    """Refuse a Download that is not plain data of the expected form (raises ValueError): a GitHub
    repository, regexes that compile, a relative program path, plain-word service arguments with
    only the known placeholders, environment names in capitals."""
    if not isinstance(spec, harnesses.Download):
        raise ValueError("not a Download")
    if not _REPO.fullmatch(spec.repo or "") or not NAME_RE.fullmatch(spec.command or ""):
        raise ValueError("repo must be owner/name and command a plain file name")
    rel = Path(spec.binary or "")
    if not spec.binary or rel.is_absolute() or ".." in rel.parts or len(spec.binary) > 200:
        raise ValueError("binary must be a relative path inside the release")
    if not spec.assets or len(spec.assets) > 8:
        raise ValueError("assets: one to eight (build, regex) pairs")
    for build, pattern in list(spec.assets) + [("", spec.tag)]:
        if not isinstance(build, str) or len(build) > 32 or not isinstance(pattern, str) or len(pattern) > 200:
            raise ValueError("assets: (build, regex) pairs of short text")
        re.compile(pattern)
    for word in spec.service:
        if not isinstance(word, str) or not _WORD.fullmatch(word) or \
                any(part.startswith("{") and part not in _PLACEHOLDERS for part in re.findall(r"\{[^}]*\}", word)):
            raise ValueError(f"service: {word!r} is not a plain word")
    for name, value in spec.env:
        if not _ENV_NAME.fullmatch(str(name)) or not _WORD.fullmatch(str(value)):
            raise ValueError(f"env: {name!r} is not NAME=plain value")
    if spec.models_env and spec.models_env not in {n for n, _v in spec.env}:
        raise ValueError("models_env must be one of env's names")
    if spec.address and not re.fullmatch(r"127\.0\.0\.1:\d{2,5}", spec.address):
        raise ValueError("address must be 127.0.0.1:<port>")


class Declared(Installer):
    """An install an adapter describes as data (harnesses.Download): the newest GitHub release whose
    tag matches, the asset for the chosen build, its SHA-256 from the release checked before anything
    is unpacked (Installer.install), a version folder, `current`, the command in ~/.local/bin, and a
    user service when it has one. Nothing of the release runs while installing."""

    def __init__(self, key: str, name: str, spec, uses_models: bool):
        check_download(spec)
        self.spec = spec
        self.key, self.name, self.command = key, name, spec.command
        self.service = f"{key}-ai-agents-map" if spec.service else ""
        self.has_service = bool(spec.service)
        self.uses_models = uses_models
        self.bin_rel = spec.binary
        self.address = spec.address
        self.builds = tuple(spec.builds) or tuple((b, b or name) for b, _p in spec.assets)
        self.login_default = spec.login_default
        self.env_file = HOME / ".config/omarchy/ai-agents-map/services" / f"{key}.env" if spec.service else HOME
        self.site = f"https://github.com/{spec.repo}"

    def default_build(self, gpu: Gpu) -> str:
        wanted = dict(self.spec.gpu_builds).get(getattr(gpu, "vendor", ""), "")
        known = [b for b, _p in self.spec.assets]
        return wanted if wanted in known else known[0]

    # An add-on's download would be the newest matching release, chosen at run time; only
    # releases pinned in release_pins.py are installed, so this path installs nothing.
    can_install = False

    def latest(self, gpu: Gpu, build: str = "") -> Release:
        raise RuntimeError(f"{self.name} is not installed or updated from here; use its own installer")

    def unpack(self, archive: Path, folder: Path):
        if self.spec.single_file:
            target = folder / self.bin_rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(archive, target)
            target.chmod(0o755)
        else:
            extract(archive, folder)

    def _values(self, models: Path | None) -> dict:
        host, _sep, port = (self.spec.address or "127.0.0.1:0").rpartition(":")
        folder = self.installed_folder() or self.default_folder
        return {"{binary}": unit_path(BIN_DIR / self.command), "{host}": host, "{port}": port,
                "{models}": str(models or ""), "{folder}": str(folder)}

    def _fill(self, word: str, values: dict) -> str:
        for key, value in values.items():
            word = word.replace(key, value)
        return word

    def env_text(self, models: Path | None, gpu: Gpu) -> str:
        if not self.spec.env:
            return ""
        values = self._values(models)
        lines = [f"# Written by AI Agents Map for {self.name}."]
        lines += [f"{name}={self._fill(value, values)}" for name, value in self.spec.env]
        return "\n".join(lines) + "\n"

    def unit_text(self, models: Path | None = None) -> str:
        import shlex
        values = self._values(models or (Path(self.models_folder()) if self.models_folder() else None))
        argv = [self._fill(word, values) for word in self.spec.service]
        env = f"EnvironmentFile={self.env_file}\n" if self.spec.env else ""
        return f"""[Unit]
Description={self.name} (installed by AI Agents Map)
After=network.target

[Service]
Type=exec
{env}ExecStart={shlex.join(argv)}
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
"""

    def models_folder(self) -> str:
        return read_env(self.env_file).get(self.spec.models_env, "") if self.spec.models_env else ""

    def set_models_folder_value(self, models: Path):
        if not self.spec.models_env:
            raise RuntimeError(f"{self.name} has no model folder setting")
        self.set_env(self.spec.models_env, str(models))
        if self.has_service:
            self.write_own(self.unit_file(), self.unit_text(models))
            _systemctl("daemon-reload")


def _installer_of(adapter, uses_models: bool):
    """An adapter's installer: its own class (installer()), else one from its Download data."""
    if adapter.installer is not None:
        return adapter.installer()
    if getattr(adapter, "download", None) is not None:
        try:
            return Declared(getattr(adapter, "key", "") or adapter.command, adapter.name, adapter.download, uses_models)
        except (ValueError, re.error):
            return None          # not of the expected form: no installer (add_harness refused it already)
    return None


def _rebuild():
    """One installer per local LLM (providers.py) and per agent this app installs itself
    (harnesses.py), from their own class or their Download data; run again when add-ons change them."""
    global INSTALLERS, AGENT_INSTALLERS
    INSTALLERS = {p.key: inst for p in providers.local()
                  if (inst := _installer_of(p, True)) is not None}
    AGENT_INSTALLERS = {h.command: inst for h in harnesses.all_harnesses()
                        if (inst := _installer_of(h, False)) is not None}


_rebuild()
providers.on_change(_rebuild)
harnesses.on_change(_rebuild)


def installer(key: str):
    return INSTALLERS.get(key) or AGENT_INSTALLERS.get(key) or TOOL_INSTALLERS.get(key)


def _models_root(path: Path) -> Path:
    """/mnt/ai/Models/llama.cpp-router -> /mnt/ai/Models (cut after the part named models)."""
    parts = path.parts
    for index, part in enumerate(parts):
        if part.lower() == "models":
            return Path(*parts[:index + 1])
    return path


def folder_suggestions(key: str, runtimes) -> list[Path]:
    """Where to put a program: beside the shared model folder (/mnt/ai/Models -> /mnt/ai/<key>),
    else the default. Hidden folders in home (~/.ollama) are not suggested."""
    found = []
    for rt in runtimes:
        if rt.models_dir:
            base = _models_root(Path(os.path.expanduser(rt.models_dir))).parent
            if base not in (HOME, Path("/")) and not str(base).startswith(str(HOME) + "/."):
                found.append(base / key)
    inst = installer(key)
    found.append(inst.default_folder if inst else HOME / ".local/share/ai-agents-map" / key)
    return list(dict.fromkeys(found))


def models_suggestions(runtimes, program_folder: Path | None = None, key: str = "") -> list[Path]:
    """The runtime's own earlier model folder (still there), then model folders already in use (the
    shared one first), then one in the program folder."""
    roots = [_models_root(Path(os.path.expanduser(rt.models_dir))) for rt in runtimes if rt.models_dir]
    roots.sort(key=lambda r: (-roots.count(r), str(r).startswith(str(HOME) + "/.")))
    own = []
    if key:
        kept = ai_core.setting("removed_models_folders")
        before = kept.get(key) if isinstance(kept, dict) else None
        if isinstance(before, str) and before.startswith("/"):
            own.append(Path(before))
        # Where Reorganize (model_layout) puts the runtime's models in the shared root.
        sub = {"ollama": "ollama", "llamacpp": "llama.cpp", "koboldcpp": "llama.cpp"}.get(key)
        if sub:
            own += [r / sub for r in dict.fromkeys(roots)]
    found = [p for p in own if p.is_dir() and not p.is_symlink()] + roots
    if program_folder is not None:
        found.append(program_folder / "models")
    return list(dict.fromkeys(found))
