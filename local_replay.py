"""One reviewed message to each selected, already loaded, same-user model."""
from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import time

import local_helper
import plugin_ai
import providers

# Fixed targets only. Model IDs and response text never become executable arguments.
COMPANIONS = {
    "maprisma-playground": ("AI Playground", ()),
    "maprisma-ai-monitor": ("AI Monitor", ()),
    "maprisma-llm-monitor": ("LLM Monitor", ("--window",)),
}
# Only built-in probes can opt in. Each specifies a fixed local API and how
# to recognize a loaded model. An empty state path means a loaded-only list.
PROVIDERS = {p.key: p.engine.replay_probe for p in providers.built_in_local()
             if getattr(p.engine, "replay_probe", None)}


def program(key):
    if key not in COMPANIONS:
        return None
    local = Path.home() / ".local"
    for folder in (local / "bin", local / "lib" / key, local / "opt" / key, Path("/usr/bin"),
                   Path("/usr/local/bin"), Path("/opt") / key, Path("/usr/lib") / key):
        path = folder / key
        try:
            if not stat.S_ISREG(path.lstat().st_mode) or not os.access(path, os.X_OK):
                continue
            for part in (path, *path.parents):
                info = part.lstat()
                if info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
                    break
            else:
                return path
        except OSError:
            continue
    return None


def launch(key):
    file = program(key)
    if file is None:
        return False
    try:
        subprocess.Popen([str(file), *COMPANIONS[key][1]], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    return True


@dataclass(frozen=True)
class Target:
    provider: str
    model: str
    revision: str

    def title(self):
        return f"{self.provider} · {self.model} · 127.0.0.1:{PROVIDERS[self.provider][0]}"


def loaded(provider, cancel):
    """Use exact case-sensitive IDs, never the list of models available for loading."""
    port, path, key, field, state_path = PROVIDERS[provider]
    status, payload = plugin_ai.local_http("GET", port, path, timeout=3, cancel=cancel,
                                          max_bytes=512 * 1024, own_only=True)
    rows = payload.get(key) if status == 200 and isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) > 500:
        return []
    found = {}
    for row in rows:
        model = row.get(field) if isinstance(row, dict) else None
        if not isinstance(model, str) or not local_helper.MODEL_NAME.fullmatch(model) or (
                local_helper.NOT_CHAT.search(model) or local_helper.REMOTE_TAG.search(model)):
            continue
        state = row
        for part in state_path:
            state = state.get(part) if isinstance(state, dict) else None
        if state_path and state != "loaded":
            continue
        revision = row.get("digest", "")
        if isinstance(revision, str) and len(revision) <= 256:
            found[model] = Target(provider, model, revision) if model not in found else None
    return [t for t in found.values() if t]


ERRORS = (OSError, RuntimeError, ValueError, TypeError, LookupError, OverflowError, RecursionError)


def choices(runtimes, cancel):
    result = []
    for rt in runtimes:
        if cancel.is_set():
            break
        if rt.installed and rt.running and rt.key in PROVIDERS and local_helper.server_port(rt) == PROVIDERS[rt.key][0]:
            try:
                result.extend(loaded(rt.key, cancel))
            except ERRORS:
                continue
    return list(dict.fromkeys(result))


def valid_text(text, limit):
    if not isinstance(text, str) or len(text) > limit or not text.strip():
        return False
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]", text):
        return False
    return len(text.encode("utf-16-le")) <= 2 * limit


def compare(text, targets, cancel):
    if not valid_text(text, 4096) or not 2 <= len(targets) <= 6 or any(
            not isinstance(t, Target) or t.provider not in PROVIDERS for t in targets
    ) or len({(t.provider, t.model) for t in targets}) != len(targets):
        raise ValueError("Invalid comparison")
    # Refuse the whole selection before sending if any destination changed.
    try:
        for target in targets:
            if cancel.is_set() or target not in loaded(target.provider, cancel):
                return []
    except ERRORS:
        return []
    results = []
    for target in targets:
        if cancel.is_set():
            break
        try:
            if target not in loaded(target.provider, cancel) or cancel.is_set():
                break
            body = {"messages": [{"role": "user", "content": text}], "stream": False,
                    "model": target.model, "temperature": 0.2, "max_tokens": 512}
            start = time.monotonic()
            status, data = plugin_ai.local_http("POST", PROVIDERS[target.provider][0], local_helper.CHAT_PATH,
                                                body, timeout=90, cancel=cancel, own_only=True, max_bytes=262144)
            elapsed = time.monotonic() - start
            if cancel.is_set():
                break
            answer = data["choices"][0]["message"]["content"]
            if status != 200 or not valid_text(answer, 8192):
                raise ValueError("Invalid answer")
            usage = data.get("usage")
            cost = usage.get("cost") if isinstance(usage, dict) else None
            if type(cost) not in (int, float) or not 0 <= cost <= 1e6 or not math.isfinite(cost):
                cost = None
            results.append((target, answer, elapsed, cost))
        except ERRORS:
            results.append((target, None, None, None))
    return results
