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

import os
import re
from dataclasses import dataclass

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

    @property
    def key(self) -> dict:
        return {"agent": self.agent, "provider": self.provider, "model": self.model}


# The local helper's run is pinned to the agent's own settings folder (its "profile"): the variable that
# would move that folder is set, for the run, to the folder its [details] reader read the provider
# from, and only a provider of the file the agent itself reads it from (exact name, exact endpoint)
# can be the helper. So the provider, endpoint and model the run uses are the ones resolved at send
# time and approved, whatever the app's own environment says. An agent that cannot be pinned this way
# (its adapter's [advise] names no profile_env, profile_option and providers_file) is never offered as
# the local helper (advisers) and never started (advise_argv, advise_env).

def pin(agent: str) -> tuple:
    """(variable, option that move its settings folder, file of its providers), or () when unknown."""
    import harnesses
    harness = harnesses.get(agent)
    found = tuple(getattr(harness, "advise_pin", ()) or ()) if harness is not None else ()
    return found if len(found) == 3 and all(isinstance(x, str) and x for x in found) else ()


def profile_dir(agent: str):
    """The settings folder the agent's providers are read from and its helper run is pinned to (an
    absolute Path), or None when the agent cannot be pinned."""
    import agent_details
    import harnesses
    harness = harnesses.get(agent) if pin(agent) else None
    folder = getattr(harness, "details_dir", "") if harness is not None else ""
    path = agent_details._expand(folder) if isinstance(folder, str) and folder else None
    return path if path is not None and path.is_absolute() else None


def advise_env(candidate, environ=None) -> dict:
    """The environment of one helper run: the app's own, the provider watcher kept from starting
    LLMs for it, and the agent pinned to profile_dir() (raises agent_guard.Refused when it cannot be)."""
    import agent_guard
    folder = profile_dir(candidate.agent)
    if folder is None:
        raise agent_guard.Refused(f"AI Agents Map cannot pin {candidate.agent} to the settings it was approved "
                                  f"with; nothing was started")
    env = dict(os.environ if environ is None else environ)
    env["AI_AGENTS_MAP_NO_PROVIDERS"] = "1"
    env[pin(candidate.agent)[0]] = str(folder)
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


def resolve_candidate(candidate: Candidate, details_for=None) -> Candidate | None:
    """Re-read the agent's current provider config from disk (its pinned settings folder) and return a
    Candidate with the provider's live endpoint (exact, and shortened for display), or None if the
    provider is gone, no longer local, or not one the pinned run would use exactly."""
    import agent_details
    if profile_dir(candidate.agent) is None:
        return None
    details_for = details_for or agent_details.details_for
    try:
        providers = details_for(candidate.agent).providers
    except Exception:
        return None
    provider = next((p for p in providers if getattr(p, "name", None) == candidate.provider), None)
    if provider is None or not _pinned_provider(candidate.agent, provider):
        return None
    live_addr = candidate_address(provider, None, fallback=candidate.address, runtime_key=candidate.runtime)
    return Candidate(candidate.agent, candidate.provider, candidate.runtime, candidate.model,
                     candidate.size, live_addr, provider.endpoint)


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
    """(argv, output format) for one question to the helper; the prompt goes on stdin. Run it with
    advise_env(candidate): an argv that would move the agent's settings folder itself is refused."""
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
    fill: dict[str, str] = {"{model}": candidate.model, "{provider}": candidate.provider}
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
