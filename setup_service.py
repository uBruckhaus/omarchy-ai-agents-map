"""Optional Maprisma worker for isolated scenarios and local model checks.

One bounded protocol-2 stdio session per operation. The GTK plugin never accepts
shell commands, provider URLs or execution plans from worker replies.
"""
import json
import os
from pathlib import Path
import select
import subprocess
import time

import llama_tune
import process_group

ROUTES = {"models.setup", "models.scenarios", "models.scenario_delete", "models.scenario_note",
          "models.benchmark", "models.measure", "models.tune", "agents.ollama_models"}
LIMIT = 2 * 1024 * 1024


def executable():
    explicit = os.environ.get("AI_AGENTS_MAP_CORE")
    paths = [Path(explicit)] if explicit else [
        root / "lib/maprisma-core" for root in
        (Path.home() / ".local/lib/maprisma", Path("/opt/maprisma"), Path("/usr/lib/maprisma"))]
    for path in paths:
        if path.is_absolute() and path.name == "maprisma-core" and llama_tune.trusted(path):
            return str(path.resolve())
    raise ValueError("These tests need a compatible Maprisma installation. Set AI_AGENTS_MAP_CORE "
                     "to the absolute path of its lib/maprisma-core to use a portable build.")


def environment():
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MAPRISMA_", "LD_"))}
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
    deadline = time.monotonic() + (900 if method in {"models.benchmark", "models.measure", "models.tune"} else 35)
    with subprocess.Popen([executable()], cwd=Path.home(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=environment(), start_new_session=True) as proc:
        seq = 0

        def call(route, data):
            nonlocal seq
            seq += 1
            payload = json.dumps(dict(protocol=2, id=seq, method=route, params=data)).encode()
            if len(payload) > 16384:
                raise ValueError("Setup request is too large")
            proc.stdin.write(payload + b"\n")
            proc.stdin.flush()
            buf = bytearray()
            while len(buf) <= LIMIT:
                if time.monotonic() > deadline or (cancel and cancel.is_set()):
                    raise RuntimeError("Check stopped.")
                if not select.select([proc.stdout], [], [], .2)[0]:
                    continue
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if b"\n" in chunk and len(buf) <= LIMIT:
                    reply = json.loads(buf)
                    if isinstance(reply, dict) and reply.get("id") == seq and isinstance(reply.get("result"), dict):
                        return reply["result"]
                    break
            raise ValueError("No valid reply. Check the installed Maprisma version and local setup.")

        task = None
        try:
            if cancel and cancel.is_set():
                raise RuntimeError("Check stopped.")
            result = call(method, params)
            task = result.get("task")
            if task is None:
                return result
            if not isinstance(task, str) or len(task) > 128:
                raise ValueError("Invalid task")
            while True:
                time.sleep(.15)
                status = call("tasks.status", {"task": task})
                if status.get("state") == "running":
                    continue
                if status.get("state") != "done" or not isinstance(status.get("result"), dict):
                    raise ValueError("Check failed. Verify the selected installation and local connection.")
                return status["result"]
        finally:
            if task and (time.monotonic() > deadline or (cancel and cancel.is_set())):
                try:
                    proc.stdin.write(json.dumps(dict(protocol=2, id=seq+1, method="tasks.cancel",
                                                     params={"task": task})).encode() + b"\n")
                except OSError:
                    pass
            try:
                proc.stdin.close()
            finally:
                process_group.end_child(proc, wait=1)
