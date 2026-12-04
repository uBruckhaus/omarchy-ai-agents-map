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
    address: str = ""       # provider's configured endpoint (normalized host:port / scheme / path)

    @property
    def key(self) -> dict:
        return {"agent": self.agent, "provider": self.provider, "model": self.model}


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
    """Re-read the agent's current provider config from disk and return a Candidate with the
    provider's live configured endpoint, or None if the provider is gone or no longer local."""
    import agent_details
    details_for = details_for or agent_details.details_for
    try:
        providers = details_for(candidate.agent).providers
    except Exception:
        return None
    provider = next((p for p in providers if getattr(p, "name", None) == candidate.provider), None)
    if provider is None or not getattr(provider, "local", False):
        return None
    live_addr = candidate_address(provider, None, fallback=candidate.address, runtime_key=candidate.runtime)
    return Candidate(candidate.agent, candidate.provider, candidate.runtime, candidate.model,
                     candidate.size, live_addr)


def advisers(installed) -> list[str]:
    """Installed agents that can be the local helper (an advise fact and what closes them in)."""
    import harnesses
    import shutil
    return [h.command for h in harnesses.all_harnesses()
            if h.advise and h.closed and h.command in installed and shutil.which(h.command)]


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
            if not provider.local:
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
                found.append(Candidate(agent, provider.name, rt.key, name, size, address))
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
    """(argv, output format) for one question to the helper; the prompt goes on stdin."""
    import agent_guard
    import harnesses
    import shutil
    argv, model, output = harnesses.get(candidate.agent).advise
    fill: dict[str, str] = {"{model}": candidate.model, "{provider}": candidate.provider}
    full: list[str] = [shutil.which(candidate.agent) or candidate.agent] + [str(a) for a in argv[1:]] \
        + [fill.get(str(a), str(a)) for a in model]
    return agent_guard.background(candidate.agent, full), output


def label(candidate: Candidate, runtime_name: str = "") -> str:
    import ai_helper
    server = runtime_name or candidate.provider
    raw = (candidate.address or "").strip()
    at = (normalize_address(raw, default_port(candidate.runtime)) or raw) if raw else ""
    if at:
        server = f"{server} at {at}"
    return " · ".join(filter(None, [ai_helper.name_of(candidate.agent), server, candidate.model]))
