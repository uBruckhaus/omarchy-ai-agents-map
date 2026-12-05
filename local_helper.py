"""The local helper: an agent connected to a local LLM program that answers AI help questions with one
of that program's models, without the web and without tokens of a plan. Nothing promises that a
question stays on this PC (the program, or a proxy behind its port, may pass it on to a cloud
model); the UI names the helper and shows ai_helper.forwarding_warning() wherever it sends. Any agent whose adapter has
an advise fact (one question, no tools, the model given by options) can be it; which agent,
provider and model is the user's choice (Settings › AI features), and the app suggests one: the
largest model the graphics card holds that is a chat model (not speech, embeddings or images).

AI help that needs the web (model advice, MCP server updates, looking up a new agent) stays with the
online agent; what works from what the app shows the agent (Smart Check's analysis, MCP server advice,
the local LLM help) goes to the local helper first when one is set up, else to the online agent.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

# Model names that are not chat models: speech, embeddings, rerankers, tokenizers, vision parts.
NOT_CHAT = re.compile(r"tts|whisper|embed|rerank|tokenizer|mmproj|clip|vae|diffusion|flux|sdxl|"
                      r"stable-?diffusion|speech|asr|vision-encoder", re.IGNORECASE)
GPU_SHARE = 0.85            # of the card's memory a helper model may take (its context needs the rest)
MIN_BYTES = 2 * 1024 ** 3   # smaller models answer AI help questions too poorly


@dataclass(frozen=True)
class Candidate:
    agent: str              # the agent's command
    provider: str           # its name for the local LLM ("llama-local")
    runtime: str            # the local LLM's key ("llamacpp")
    model: str              # the model as the local LLM names it
    size: int = 0           # its file, bytes (0: not known)
    address: str = ""       # provider's configured endpoint, shortened for display (host:port / scheme / path)
    endpoint: str = ""      # that endpoint exactly as the agent's file has it: what the run sends to (consent keys on it)
    # The run's own providers file (models.json text), written by resolve_candidate from the same parse
    # endpoint came from: one provider (SNAPSHOT_PROVIDER), that endpoint, this model, its key.
    profile: str = field(default="", compare=False, repr=False)

    @property
    def key(self) -> dict:
        return {"agent": self.agent, "provider": self.provider, "model": self.model}


# The local helper's run never reads the agent's live settings (2.3.9). resolve_candidate parses the
# agent's providers file once; the consent id (reports_ctl.consent_id) and the run's own profile both
# come from that one parse: a new private folder per run (run_profile: 0700, under $XDG_RUNTIME_DIR or
# the app's cache, removed afterwards) that holds only a models.json we write with one provider
# (SNAPSHOT_PROVIDER), the approved endpoint, the chosen model and the key that parse read. The variable
# that moves the agent's settings folder points there for the run (advise_env), an argv with the option
# that would move it is refused (advise_argv), and variables that could point the run elsewhere are
# not passed on (STEERING). An agent that cannot be pinned this way (its adapter's [advise] names no
# profile_env, profile_option and providers_file, or a providers file other than Pi's models.json) is
# never offered as the local helper (advisers) and never started.

SNAPSHOT_FILE = "models.json"                 # Pi's providers file: the only form run_profile writes
SNAPSHOT_PROVIDER = "ai-agents-map-helper"    # the run's one provider: not a built-in id (no built-in
                                              # models, stored logins or base-URL variables apply to it)
SNAPSHOT_MODEL_KEYS = ("input", "reasoning", "compat", "contextWindow", "maxTokens")   # never baseUrl/headers
# Inherited variables that could move the run's settings or its requests: Pi's own (PI_*), base-URL
# overrides of built-in providers, proxies, and Node options (the run's code).
STEERING = re.compile(r"^(PI_.*|.*_BASE_URL|.*_RESOURCE_NAME|.*_PROXY|NODE_OPTIONS)$", re.IGNORECASE)


def pin(agent: str) -> tuple:
    """(variable, option that move its settings folder, file of its providers), or () when unknown."""
    import harnesses
    harness = harnesses.get(agent)
    found = tuple(getattr(harness, "advise_pin", ()) or ()) if harness is not None else ()
    return found if (len(found) == 3 and all(isinstance(x, str) and x for x in found)
                     and found[2] == SNAPSHOT_FILE) else ()


def profile_dir(agent: str):
    """The settings folder the agent's providers are read from (an absolute Path), or None when the
    agent cannot be pinned. Its helper runs never use it: they get run_profile()'s folder."""
    import agent_details
    import harnesses
    harness = harnesses.get(agent) if pin(agent) else None
    folder = getattr(harness, "details_dir", "") if harness is not None else ""
    path = agent_details._expand(folder) if isinstance(folder, str) and folder else None
    return path if path is not None and path.is_absolute() else None


def runs_dir(environ=None) -> Path:
    """Where the helper runs' own folders are made: $XDG_RUNTIME_DIR/<app>/helper-runs when that runtime
    folder is a real 0700 folder of this account (tmpfs), else the app's cache folder."""
    import identity
    import plugin_ai
    env = os.environ if environ is None else environ
    runtime = env.get("XDG_RUNTIME_DIR") or ""
    if os.path.isabs(runtime) and plugin_ai._private_dir_ok(runtime):
        return Path(runtime) / identity.short_name() / "helper-runs"
    return identity.cache_dir() / "helper-runs"


@contextlib.contextmanager
def run_profile(candidate):
    """One helper run's own settings folder (yields its Path): new (mkdtemp, 0700) in runs_dir(), with
    only the candidate's snapshot (its models.json, 0600). Removed when the block ends: after the run,
    also when it failed, timed out or was cancelled (the run has ended its process group by then)."""
    import shutil
    import tempfile
    import agent_guard
    import plugin_ai
    if not candidate.profile or not pin(candidate.agent):
        raise agent_guard.Refused(f"AI Agents Map cannot pin {candidate.agent} to the settings it was approved "
                                  f"with; nothing was started")
    base = runs_dir()
    os.close(plugin_ai.pin_private_dir(base))          # 0700, this account's, not a link
    folder = Path(tempfile.mkdtemp(prefix="run-", dir=base))
    try:
        plugin_ai.write_private_file(folder, SNAPSHOT_FILE, candidate.profile, prune=False)
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def advise_env(candidate, folder, environ=None) -> dict:
    """The environment of one helper run in run_profile()'s `folder`: the app's own without STEERING
    variables, the provider watcher kept from starting LLMs for it, and the agent's settings folder
    variable set to `folder` (raises agent_guard.Refused when the agent cannot be pinned)."""
    import agent_guard
    found = pin(candidate.agent)
    if not found or profile_dir(candidate.agent) is None or folder is None:
        raise agent_guard.Refused(f"AI Agents Map cannot pin {candidate.agent} to the settings it was approved "
                                  f"with; nothing was started")
    env = {k: v for k, v in (os.environ if environ is None else environ).items() if not STEERING.match(k)}
    env["AI_AGENTS_MAP_NO_PROVIDERS"] = "1"
    env[found[0]] = str(folder)
    return env


def _pinned_provider(agent: str, provider) -> bool:
    """A provider the pinned run uses exactly: local, from the file the agent reads, with an endpoint."""
    found = pin(agent)
    return (bool(found) and bool(getattr(provider, "local", False))
            and getattr(provider, "source", "") == found[2] and bool(getattr(provider, "endpoint", "")))


def default_port(runtime_key: str) -> int | None:
    """The first usual port of a local LLM runtime key, when known."""
    if not runtime_key:
        return None
    import llm_engine
    ports = llm_engine.of(runtime_key).ports
    return ports[0] if ports else None


def normalize_address(raw: str, default_port: int | None = None) -> str:
    """Normalize a local LLM endpoint to host:port (plus https:// or non-/v1 path when set).
    `default_port` applies only to schemeless host-only addresses."""
    import agent_details
    scheme, host, port, path = agent_details.parse_endpoint(raw, default_port=default_port)
    return agent_details.format_endpoint(scheme, host, port, path) if host else ""


def candidate_address(provider, rt=None, fallback: str = "", runtime_key: str = "") -> str:
    """The endpoint the agent will actually contact for this provider: always from the provider's
    own configured address or port first, falling back to the detected runtime address only when
    the provider configuration names neither."""
    import agent_details
    rt_key = runtime_key or (getattr(rt, "key", "") if rt is not None else "")
    dflt = default_port(rt_key)
    rt_raw = getattr(rt, "address", "") if rt is not None else fallback
    rt_addr = normalize_address(rt_raw, dflt)
    raw_prov = (getattr(provider, "address", "") or "").strip() if provider is not None else ""
    raw_port = getattr(provider, "port", None) if provider is not None else None
    prov_port = (raw_port if isinstance(raw_port, int) and not isinstance(raw_port, bool)
                 and 1 <= raw_port <= 65535 else None)
    if raw_prov:
        return normalize_address(raw_prov, prov_port or dflt)
    if prov_port is not None:
        if rt_addr:
            _scheme, rt_host, rt_port, _path = agent_details.parse_endpoint(rt_addr)
            if rt_port == prov_port:
                return rt_addr
            if rt_host in agent_details.LOCAL_HOSTS:
                return agent_details.format_endpoint("http", rt_host, prov_port)
        return f"127.0.0.1:{prov_port}"
    return rt_addr


def _runtime_for(provider, runtimes):
    """The installed runtime matching a local provider: one detected on its configured port
    (preferring the provider's own runtime when two share a port), else provider.runtime."""
    import inventory
    usual = next((r for r in runtimes if r.installed and provider.runtime in (r.name, r.key)), None)
    port = getattr(provider, "port", None)
    if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
        here = [r for r in runtimes if r.installed and inventory.address_port(getattr(r, "address", "")) == port]
        if here:
            return usual if usual in here else here[0]
    return usual


def read_providers(agent: str) -> dict:
    """One parse of the agent's providers file in profile_dir(): {provider name: its entry}, {} when
    the agent cannot be pinned or the file cannot be read."""
    import agent_details
    found, folder = pin(agent), profile_dir(agent)
    providers = agent_details.read_json(folder / found[2]).get("providers") if found and folder is not None else None
    return providers if isinstance(providers, dict) else {}


def _profile_text(entry: dict, endpoint: str, model: str) -> str:
    """The run's models.json: SNAPSHOT_PROVIDER with the approved endpoint, the provider's api and key
    (and authHeader) as `entry` has them, and one model (its id, and only SNAPSHOT_MODEL_KEYS of its
    entry: never a baseUrl or headers of its own). No other provider, setting or file."""
    models = entry.get("models") if isinstance(entry.get("models"), list) else []
    own = next((m for m in models if isinstance(m, dict) and m.get("id") == model), {})
    api = next((a for a in (entry.get("api"), own.get("api")) if isinstance(a, str) and a), "openai-completions")
    provider = {"baseUrl": endpoint, "api": api,
                "models": [{"id": model, "name": model, **{k: own[k] for k in SNAPSHOT_MODEL_KEYS if k in own}}]}
    if isinstance(entry.get("apiKey"), str):
        provider["apiKey"] = entry["apiKey"]
    if isinstance(entry.get("authHeader"), bool):
        provider["authHeader"] = entry["authHeader"]
    return json.dumps({"providers": {SNAPSHOT_PROVIDER: provider}}, indent=2)


def resolve_candidate(candidate: Candidate) -> Candidate | None:
    """The candidate as the agent's providers file has it now, from one parse of that file: its exact
    endpoint (and shortened for display) and the run's profile (_profile_text) from the same entry.
    None if the provider is gone, no longer local, or not one the pinned run would use exactly."""
    import agent_details
    entry = read_providers(candidate.agent).get(candidate.provider)
    if not isinstance(entry, dict):
        return None
    provider = agent_details.provider_for_url(candidate.provider, entry.get("baseUrl"), source=SNAPSHOT_FILE)
    if not _pinned_provider(candidate.agent, provider):
        return None
    live_addr = candidate_address(provider, None, fallback=candidate.address, runtime_key=candidate.runtime)
    return Candidate(candidate.agent, candidate.provider, candidate.runtime, candidate.model,
                     candidate.size, live_addr, provider.endpoint,
                     _profile_text(entry, provider.endpoint, candidate.model))


def snapshot(candidate: Candidate) -> Candidate:
    """The values one helper run uses: a candidate resolve_candidate made (its profile) as it is, never
    read again; else resolved now, and refused when the endpoint it was shown with has moved."""
    import agent_guard
    if candidate.profile:
        return candidate
    live = resolve_candidate(candidate)
    if live is None or (candidate.endpoint and live.endpoint != candidate.endpoint):
        raise agent_guard.Refused(f"AI Agents Map cannot pin {candidate.agent} to the settings it was approved "
                                  f"with; nothing was started")
    return live


def advisers(installed) -> list[str]:
    """Installed agents that can be the local helper (an advise fact, what closes them in, and a
    settings folder its run can be pinned to)."""
    import harnesses
    import shutil
    return [h.command for h in harnesses.all_harnesses()
            if h.advise and h.closed and h.command in installed and shutil.which(h.command)
            and profile_dir(h.command) is not None]


def candidates(installed, runtimes, details_for=None, size_of=None) -> list[Candidate]:
    """Every (agent, local LLM it is connected to, chat model of that LLM)."""
    import agent_details
    import llm_engine
    details_for = details_for or agent_details.details_for
    found = []
    for agent in advisers(installed):
        try:
            providers = details_for(agent).providers
        except Exception:
            continue
        for provider in providers:
            if not _pinned_provider(agent, provider):
                continue
            rt = _runtime_for(provider, runtimes)
            if rt is None:
                continue
            address = candidate_address(provider, rt)
            for model in rt.models or ():
                name = str(model)
                if NOT_CHAT.search(name):
                    continue
                try:
                    size = size_of(rt, name) if size_of else llm_engine.of(rt).model_size(rt, name)
                except (OSError, ValueError):
                    size = 0
                found.append(Candidate(agent, provider.name, rt.key, name, size, address, provider.endpoint))
    return found


def suggest(found: list[Candidate], vram: int) -> Candidate | None:
    """The largest chat model that fits the card (with room for its context); without sizes or a card
    the first one."""
    if not found:
        return None
    limit = vram * GPU_SHARE if vram else 0
    sized = [c for c in found if c.size >= MIN_BYTES and (not limit or c.size <= limit)]
    if sized:
        return max(sized, key=lambda c: c.size)
    return found[0] if not any(c.size for c in found) else None


def chosen(found: list[Candidate], setting) -> Candidate | None:
    """The helper confirmed in Settings, while it is still there (its agent, provider and model)."""
    if not isinstance(setting, dict):
        return None
    return next((c for c in found if c.key == {k: setting.get(k) for k in ("agent", "provider", "model")}), None)


def advise_argv(candidate: Candidate) -> tuple[list[str], str]:
    """(argv, output format) for one question to the helper; the prompt goes on stdin. Its provider is
    SNAPSHOT_PROVIDER: run it in run_profile(candidate) with advise_env(); an argv that would move the
    agent's settings folder itself is refused."""
    import agent_guard
    import harnesses
    import shutil
    option = pin(candidate.agent)[1:2]
    if not option or profile_dir(candidate.agent) is None:
        raise agent_guard.Refused(f"AI Agents Map cannot pin {candidate.agent} to the settings it was approved "
                                  f"with; nothing was started")
    argv, model, output = harnesses.get(candidate.agent).advise
    if any(str(v).startswith("-") or not str(v) for v in (candidate.model, candidate.provider)):
        raise agent_guard.Refused(f"{candidate.agent}: that provider or model name cannot be passed on; "
                                  f"nothing was started")
    fill: dict[str, str] = {"{model}": candidate.model, "{provider}": SNAPSHOT_PROVIDER}
    full: list[str] = [shutil.which(candidate.agent) or candidate.agent] + [str(a) for a in argv[1:]] \
        + [fill.get(str(a), str(a)) for a in model]
    closed = agent_guard.background(candidate.agent, full)
    if any(a == option[0] or a.startswith(option[0] + "=") for a in closed[1:]):
        raise agent_guard.Refused(f"{candidate.agent}'s helper command chooses its own settings folder; "
                                  f"nothing was started")
    return closed, output


def label(candidate: Candidate, runtime_name: str = "") -> str:
    import ai_helper
    server = runtime_name or candidate.provider
    raw = (candidate.address or "").strip()
    at = (normalize_address(raw, default_port(candidate.runtime)) or raw) if raw else ""
    if at:
        server = f"{server} at {at}"
    return " · ".join(filter(None, [ai_helper.name_of(candidate.agent), server, candidate.model]))
