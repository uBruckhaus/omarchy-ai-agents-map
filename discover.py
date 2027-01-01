"""Local discovery and explicit directory requests. No GTK or network at import time."""
from dataclasses import dataclass
import json
import locale
import re
from pathlib import Path

import acp_detection
import mcp_catalog
import mcp_registry
import skills_web

LANGS = ("en", "de", "es", "fr", "it", "nl", "pl", "pt")
WORDS = "invoices receipts bills documents folders PDFs"
TEXT = json.loads((Path(__file__).parent / "data/discover.json").read_text(encoding="utf-8"))
TASKS = {
    "filesystem": ("Organize my documents", "Start with one read-only folder.",
                   "organize organise organizes organises sort sorts find finds read reads search searches",
                   "files file document documents folder folders invoice invoices receipt receipts pdf pdfs"),
    "git": ("Review commits", "Git can change the repository. Review each command.",
            "check show review compare inspect", "commit commits repository repositories diffs branches"),
    "memory": ("Remember my preferences", "Memory saves facts locally. Leave out secrets.",
               "remember remembers recall save store", "facts preferences details notes"),
}


def words(text):
    return re.findall(r"[^\W_]+", text.casefold())


def goal(query, tr):
    tokens = set(words(query))
    if len(tokens) < 2 or len(query) > 300:
        return None

    def matches(example, warning, actions, objects):
        return words(query) == words(tr(example)) or all(
            tokens.intersection(words(v + " " + tr(v))) for v in (actions, objects))

    goals = [key for key, task in TASKS.items() if matches(*task)]
    return goals[0] if len(goals) == 1 else None


def available_ram():
    try:
        with open("/proc/meminfo") as info:
            return next(int(line.split()[1]) * 1024 for line in info if line.startswith("MemAvailable:"))
    except (OSError, StopIteration, ValueError, IndexError):
        return None


def language():
    try:
        lang = (locale.getlocale()[0] or "").split("_")[0]
    except ValueError:
        lang = ""
    return lang if lang in LANGS else "en"


def translate(key, lang):
    return TEXT[key][LANGS.index(lang)] if key in TEXT else key


@dataclass
class Item:
    source: str
    kind: str
    title: str
    about: str
    data: object
    keywords: str = ""

    @property
    def connected(self):
        return self.source == "saved" and bool(self.data.agents)

    def matches(self, query, kind, where, tr):
        if kind != "All" and self.kind != kind:
            return False
        if where == "Connected" and not self.connected:
            return False
        if where == "On this PC" and self.source in ("online", "pick"):
            return False
        if self.source == "online":
            return True  # the directory already ranked these for the query
        if where == "Online":
            return False
        text = " ".join((self.title, self.about, self.keywords, self.kind, tr(self.kind))).casefold()
        if self.source != "pick":
            return all(word in text for word in query.casefold().split())
        if self.data.key == goal(query, tr):
            return True
        terms = words(text)
        parts = words(query)
        return not query.strip() or bool(parts) and all(any(t.startswith(p) for t in terms) for p in parts)


MCP, SKILLS, ACP = "MCP servers", "Skills", "Editor links · ACP"


def inventory(facts, agents, programs, folders, tr):
    for server in facts.mcp:
        yield Item("saved", MCP, server.id, server.target, server, " ".join(server.agents))
    for group in facts.skill_sets:
        yield Item("saved", SKILLS, group.path, ", ".join(group.skills), group, " ".join(group.agents))
    for program in programs or ():
        if not program.configured:
            yield Item("found", MCP, program.name, program.program, program)
    saved = {g.path for g in facts.skill_sets}
    for group in folders or ():
        if group.path not in saved:
            yield Item("found", SKILLS, group.origin, group.path + " · " + ", ".join(group.skills), group)
    for pick in mcp_catalog.PICKS:
        hints = [pick.key, pick.maker, pick.about, *map(tr, pick.tries)]
        if pick.key == "filesystem":
            hints.extend(TEXT[WORDS])
        yield Item("pick", MCP, pick.title, tr(pick.about), pick, " ".join(hints))
    for agent in agents:
        if agent.installed and acp_detection.detect_agent_acp(agent.command, installed=True)["supported"]:
            yield Item("agent", ACP, agent.name, tr("Check editor support in agent details."), agent,
                       agent.command + " ACP editor")


class Directories:
    """A search owns its pending requests. Replacing it invalidates both callbacks."""
    def __init__(self, query):
        self.query = query
        self.pending = {MCP, SKILLS}
        self.errors = set()
        self.rows = {}
        self.cursor = ""

    def request(self, kind):
        if kind == MCP:
            return mcp_registry.search(self.query, cursor=self.cursor)
        return skills_web.search(self.query), ""

    def receive(self, kind, response):
        self.pending.discard(kind)
        if response is None:
            self.errors.add(kind)
            return
        self.errors.discard(kind)
        results, cursor = response
        if kind == MCP:
            self.cursor = cursor if len(self.rows) < 200 else ""
        for row in results[:40]:
            if kind == MCP:
                key = kind, row.name, row.version
                item = Item("online", kind, row.title or row.short, row.name + " · " + row.description, row)
            else:
                key = kind, row.repo, row.skill_id
                item = Item("online", kind, row.name, f"github.com/{row.repo} · {row.skill_id}", row)
            self.rows[key] = item


def filesystem(folder, write=False, consent=False):
    """Use only the exact built-in definition whose confinement flags were checked."""
    if write and not consent:
        raise ValueError("Review write access first.")
    path = Path(folder.strip()).expanduser()
    if not path.is_absolute() or not path.is_dir() or path.resolve() == Path("/"):
        raise ValueError("Choose folder")
    pick = next(p for p in mcp_catalog.PICKS if p.key == "filesystem")
    server = mcp_catalog.resolve(pick, ask=lambda *_: "2.6.0")
    option = server.options[int(write)]
    return mcp_registry.fill(option.entry, {option.needs[0].name: str(path.resolve(strict=True))})
