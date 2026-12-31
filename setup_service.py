"""One bounded request to the bundled local model checker, launched only on demand."""
import hashlib
import json
import os
from pathlib import Path
import platform
import secrets
import shutil

import ai_core
import llama_tune

ROUTES = {"models.setup", "models.scenarios", "models.scenario_delete",
          "models.benchmark", "models.measure", "models.tune", "agents.ollama_models"}
LIMIT = 2 * 1024 * 1024
WORKER = Path(__file__).resolve().parent / "worker" / "maprisma-core"
DIGEST = "d77aa690443d499b0c498df50a171b102e372d8e219a9a4885af5f6975e017cd"


def executable():
    if platform.machine() != "x86_64":
        raise ValueError("Local model checks require the Linux x86-64 build.")
    if (not WORKER.parent.is_symlink() and not WORKER.is_symlink()
            and llama_tune.trusted(WORKER) and WORKER.stat().st_size <= 16 * 1024 * 1024):
        with WORKER.open("rb") as binary:
            if hashlib.file_digest(binary, "sha256").hexdigest() == DIGEST:
                return str(WORKER)
    raise ValueError("The included local checker is missing or changed. Reinstall AI Agents Map.")


def environment():
    keys = ("HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_ALL", "TZ", "MISE_DATA_DIR",
            "XDG_CURRENT_DESKTOP", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    env = {k: os.environ[k] for k in keys if k in os.environ}
    root = Path.home() / ".local/state/ai-agents-map/checks"
    for kind in ("config", "cache", "state"):
        env[f"XDG_{kind.upper()}_HOME"] = str(root / kind)
    env["AI_AGENTS_MAP_NO_PROVIDERS"] = "1"
    return env


def request(method, params, cancel=None):
    if cancel and cancel.is_set():
        raise RuntimeError("Check stopped.")
    if method not in ROUTES:
        raise ValueError("Unsupported setup action")
    payload = json.dumps(dict(protocol=2, id=1, method=method, params=params)).encode()
    if len(payload) > 16384:
        raise ValueError("Setup request is too large")
    timeout = 900 if method in {"models.benchmark", "models.measure", "models.tune"} else 35
    env = environment()
    relay = None
    if method == "models.benchmark":
        path = Path("/tmp") / ("maprisma-check-" + secrets.token_hex(12))
        path.mkdir(mode=0o700)
        relay = path
        env["AI_AGENTS_MAP_RELAY"] = str(path)
    try:
        output, ok = ai_core.read_bounded_output([executable()], cwd=str(Path.home()), stdin=payload + b"\n",
                                                  env=env, max_bytes=LIMIT, timeout=timeout, cancel=cancel)
    finally:
        if relay is not None:
            shutil.rmtree(relay, ignore_errors=True)
    if cancel and cancel.is_set():
        raise RuntimeError("Check stopped.")
    if ok:
        reply = json.loads(output)
        if isinstance(reply, dict) and reply.get("id") == 1 and isinstance(reply.get("result"), dict):
            return reply["result"]
    raise ValueError("Check unavailable. Verify that the agent, provider and selected model are installed.")
