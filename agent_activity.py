"""Which running agents are working right now (using tokens), not just open at their prompt:
the map's flowing lines follow this.

An agent counts as working when any of these says so (all read-only, cheap, every 2 s):
- herdr shows its pane as "working";
- its process uses the CPU (a coding agent streams and redraws while it works and is all but
  idle at its prompt): the CPU time of its processes and their finished children, from
  /proc/<pid>/stat of this user's own processes;
- its session files were written in the last few seconds (each answer and tool call is
  appended there; its adapter's activity fact lists where);
- the local LLM it uses now is generating (the graphics card is busy with a loaded model);
- the session file it has open is in the middle of a turn: begun, not yet ended (Codex writes
  task_started … task_complete), also while the model thinks or a command runs for a long time
  and nothing else moves.
"""

import os
import re
import stat
from itertools import islice
import time

import agent_details
import harnesses

CPU_BUSY = 0.02                  # share of one core over the last interval that counts as working
RECENT = 8                       # seconds: session files written this recently
TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
TURN_TAIL = 64 * 1024            # bytes read from the end of an open session file
TURN_MARK = re.compile(rb'"type"\s*:\s*"(task_started|task_complete|turn_aborted)"')
TURN_STALE = 30 * 60             # a turn begun but not written to for this long: ended without a mark


class TurnReader:
    """Bounded rollout reads. Cache identity and state, never message text."""
    LIMIT = 4 * 1024 * 1024

    def __init__(self):
        self.cache = {}
        self.remaining = 3 * self.LIMIT

    def active(self, path, wall):
        if self.remaining <= 0:
            return False
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                st = os.fstat(fd)
                if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                        or wall - st.st_mtime > TURN_STALE):
                    return False
                key = st.st_dev, st.st_ino
                size, stamp = st.st_size, st.st_mtime_ns
                old = self.cache.get(key)
                if old and old[:2] == (size, stamp):
                    return old[2]
                appended = old and old[0] < size and old[1] <= stamp
                start = max(0, old[0] - 256) if appended else 0
                needed = size - start
                limit = min(needed, self.LIMIT)
                active = False
                for length in sorted({min(limit, TURN_TAIL), limit}):
                    if length > self.remaining:
                        return False
                    self.remaining -= length
                    data = os.pread(fd, length, size - length)
                    if len(data) != length:
                        return False
                    marks = TURN_MARK.findall(data)
                    if marks:
                        active = marks[-1] == b"task_started"
                        break
                else:
                    active = bool(appended and needed <= self.LIMIT and old[2])
                if len(self.cache) >= 32 and key not in self.cache:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[key] = size, stamp, active
                return active
            finally:
                os.close(fd)
        except OSError:
            return False

    def recent(self, root, wall):
        # Codex stores rollouts under year/month/day. Never follow directory links.
        stack, files, budget = [(root, 0)], [], 4096
        while stack and budget:
            folder, depth = stack.pop()
            try:
                if not stat.S_ISDIR(os.lstat(folder).st_mode):
                    continue
                with os.scandir(folder) as entries:
                    for entry in islice(entries, budget):
                        budget -= 1
                        if depth < 3 and entry.is_dir(follow_symlinks=False):
                            stack.append((entry.path, depth + 1))
                        elif entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                            stamp = entry.stat(follow_symlinks=False).st_mtime
                            if wall - stamp <= TURN_STALE:
                                files.append((stamp, entry.path))
                stack.sort()
            except OSError:
                continue
        return any(self.active(path, wall) for _, path in sorted(files, reverse=True)[:3])


def in_turn(pid: int, proc: str = "/proc", wall: float | None = None, reader=None) -> bool:
    """One of this user's processes has a session file (.jsonl) open whose last turn mark is a
    beginning: it works on that turn now."""
    wall = time.time() if wall is None else wall
    try:
        if os.stat(f"{proc}/{pid}").st_uid != os.getuid():
            return False
        fds = os.listdir(f"{proc}/{pid}/fd")[:512]
    except OSError:
        return False
    reader = reader or TurnReader()
    for fd in fds:
        try:
            target = os.readlink(f"{proc}/{pid}/fd/{fd}")
        except OSError:
            continue
        if not target.endswith(".jsonl"):
            continue
        if reader.active(target, wall):
            return True
    return False


def cpu_ticks(pid: int, proc: str = "/proc") -> int | None:
    """utime + stime + cutime + cstime of one of this user's processes, None if gone or not ours."""
    try:
        if os.stat(f"{proc}/{pid}").st_uid != os.getuid():
            return None
        with open(f"{proc}/{pid}/stat", "rb") as handle:
            stat = handle.read(4096)
        fields = stat[stat.rindex(b")") + 2:].split()
        return sum(int(x) for x in fields[11:15])      # fields 14-17 of stat
    except (OSError, ValueError, IndexError):
        return None


class Activity:
    """Remembers the last CPU reading per process, to tell how busy each agent was since."""

    def __init__(self):
        self.turns = TurnReader()
        self.last = {}               # pid -> (ticks, monotonic seconds)

    def cpu(self, pids_by_agent: dict, proc: str = "/proc", now: float | None = None) -> dict:
        """{agent: share of one core its processes used since the last call} (0 the first time)."""
        now = time.monotonic() if now is None else now
        shares, seen = {}, {}
        for agent, pids in pids_by_agent.items():
            used = 0.0
            for pid in pids[:32]:
                ticks = cpu_ticks(pid, proc)
                if ticks is None:
                    continue
                seen[pid] = (ticks, now)
                before = self.last.get(pid)
                if before is not None and now > before[1]:
                    used += max(0, ticks - before[0]) / TICKS / (now - before[1])
            shares[agent] = used
        self.last = seen
        return shares

    def working(self, pids_by_agent: dict, herdr_states: dict | None = None,
                generating_for: set | frozenset = frozenset(),
                proc: str = "/proc", now: float | None = None, wall: float | None = None) -> set:
        """The agents (of pids_by_agent, the running ones) that work right now.
        herdr_states: {agent: set of herdr states of its panes}; generating_for: agents whose
        local LLM is generating now."""
        shares = self.cpu(pids_by_agent, proc, now)
        wall = time.time() if wall is None else wall
        self.turns.remaining = 3 * self.turns.LIMIT
        busy = set()
        for agent in pids_by_agent:
            states = (herdr_states or {}).get(agent, set())
            if "working" in states or agent in generating_for or shares.get(agent, 0) >= CPU_BUSY:
                busy.add(agent)
                continue
            paths = list(agent_details.activity(agent))
            newest = agent_details.newest_mtime(paths)
            if newest is not None and wall - newest.timestamp() <= RECENT:
                busy.add(agent)
            elif any(in_turn(pid, proc, wall, self.turns) for pid in pids_by_agent[agent][:8]):
                busy.add(agent)
            elif (pids_by_agent[agent] and getattr(harnesses.get(agent), "session_files", "") == "codex-files"
                  and any(
                    self.turns.recent(agent_details._expand(path), wall)
                    for path in paths if path.endswith("/sessions"))):
                busy.add(agent)
        return busy
