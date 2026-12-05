"""The local helper: a model server on this computer (llama.cpp, Ollama, LM Studio, vLLM, Jan, KoboldCpp
or Strata, as the map detects them) that answers the AI help needing no web with one of its models, without
tokens of a plan. Since 2.4.0 the app asks the server itself; no agent program (Pi or any other) is ever
started for it, and the agent helpers of 2.3.x are void.

Where a question goes: http://127.0.0.1:<port>/v1/chat/completions (CHAT_PATH, the OpenAI-compatible chat
path every one of these servers serves), the address built here from a port number and never from a URL
anyone wrote, through plugin_ai.local_http: a plain socket to 127.0.0.1 (no proxy, no name lookup), only on
the model-server ports plugin_ai knows (plugin_ai.LOCAL_PORTS), plugin_ai.port_is_trusted() as a first
filter, and plugin_ai.check_peer() on the connected socket before the first byte, both with own_only=True:
the socket that accepted this very connection belongs to this user's own uid (a system service, uid <= 999,
is not enough). Otherwise nothing is sent. One request per question, never retried.

Nothing promises that a question stays on this PC (the server, or a proxy behind its port, may pass it on to
a cloud model); the UI names the server and its address and shows ai_helper.forwarding_warning() wherever it
sends. Which server and model is the user's choice (Settings › AI features › Local helper); the app suggests
the largest chat model the graphics card holds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import plugin_ai

# Model names that are not chat models: speech, embeddings, rerankers, tokenizers, vision parts.
NOT_CHAT = re.compile(r"tts|whisper|embed|rerank|tokenizer|mmproj|clip|vae|diffusion|flux|sdxl|"
                      r"stable-?diffusion|speech|asr|vision-encoder", re.IGNORECASE)
REMOTE_TAG = re.compile(r"[:-]cloud$", re.IGNORECASE)   # Ollama's cloud models: left out (best effort only)
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")
GPU_SHARE = 0.85            # of the card's memory a helper model may take (its context needs the rest)
MIN_BYTES = 2 * 1024 ** 3   # smaller models answer AI help questions too poorly
CHAT_PATH = "/v1/chat/completions"
TEMPERATURE = 0.2


@dataclass(frozen=True)
class Candidate:
    runtime: str            # the model server's key ("llamacpp", "ollama", "lmstudio", "vllm", …)
    name: str               # its name as the map shows it ("llama.cpp")
    port: int               # its port on 127.0.0.1: the only thing the send is built from
    model: str              # the model as the server names it
    size: int = 0           # its file, bytes (0: not known)

    @property
    def key(self) -> dict:
        """What Settings keeps (ai_local_helper) and the consent is keyed on (reports_ctl.consent_id)."""
        return {"runtime": self.runtime, "port": self.port, "model": self.model}

    @property
    def address(self) -> str:
        return f"{plugin_ai.LOCAL_HOST}:{self.port}"

    @property
    def agent(self) -> str:
        """Who answers, as the run log, the protocol and the progress box name it: the server (no agent runs)."""
        return self.name or self.runtime


def valid(candidate) -> bool:
    """A Candidate the app may ask: a known model-server port (plugin_ai.LOCAL_PORTS) and a plain model name."""
    port = getattr(candidate, "port", None)
    return (isinstance(candidate, Candidate) and isinstance(port, int) and not isinstance(port, bool)
            and port in plugin_ai.LOCAL_PORTS.values() and isinstance(candidate.runtime, str)
            and bool(candidate.runtime) and isinstance(candidate.model, str) and bool(MODEL_NAME.match(candidate.model)))


def server_port(rt) -> int | None:
    """The port a detected model server serves on: from its address, else its usual one."""
    import inventory
    port = inventory.address_port(getattr(rt, "address", "") or "")
    return port if port is not None else default_port(getattr(rt, "key", ""))


def candidates(runtimes, size_of=None) -> list[Candidate]:
    """Every (installed model server on a port plugin_ai asks, chat model of it)."""
    import llm_engine
    found = []
    for rt in runtimes:
        if not getattr(rt, "installed", False):
            continue
        port = server_port(rt)
        if port not in plugin_ai.LOCAL_PORTS.values():
            continue
        for model in rt.models or ():
            name = str(model)
            if NOT_CHAT.search(name) or REMOTE_TAG.search(name) or not MODEL_NAME.match(name):
                continue
            try:
                size = size_of(rt, name) if size_of else llm_engine.of(rt).model_size(rt, name)
            except (OSError, ValueError):
                size = 0
            found.append(Candidate(rt.key, rt.name, port, name, size or 0))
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


def setting() -> dict:
    """The helper confirmed in Settings ({runtime, port, model}); {} when none, or when it is one of the
    agent helpers before 2.4.0 ({agent, provider, model}: void)."""
    import ai_core
    value = ai_core.setting("ai_local_helper")
    return dict(value) if isinstance(value, dict) and set(value) == {"runtime", "port", "model"} else {}


def chosen(found: list[Candidate], setting_value) -> Candidate | None:
    """The helper confirmed in Settings, while it is still there (its server, port and model)."""
    if not isinstance(setting_value, dict) or set(setting_value) != {"runtime", "port", "model"}:
        return None
    return next((c for c in found if c.key == setting_value), None)


def ask(candidate: Candidate, prompt: str, *, timeout: float = plugin_ai.TIMEOUT, cancel=None) -> tuple:
    """(answer text, plugin_ai.Usage or None) of one chat request to the candidate's server: POST CHAT_PATH
    on 127.0.0.1:<port> through plugin_ai.local_http (own_only: the accepting socket is this user's own,
    checked before the first byte). Raises plugin_ai.AskError; exactly one request, never a second or
    weaker one."""
    if not valid(candidate):
        raise plugin_ai.AskError("not a model server AI Agents Map can ask")
    text = prompt.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
    body = {"model": candidate.model, "stream": False, "temperature": TEMPERATURE,
            "messages": [{"role": "user", "content": text}]}
    code, data = plugin_ai.local_http("POST", candidate.port, CHAT_PATH, body, timeout=timeout, cancel=cancel,
                                      own_only=True)
    if code == 503:
        raise plugin_ai.AskError(f"{candidate.agent} is still loading the model: ask again in a moment")
    if not 200 <= code < 300 or not isinstance(data, dict):
        error = data.get("error") if isinstance(data, dict) else None
        message = error.get("message") if isinstance(error, dict) else error
        raise plugin_ai.AskError(f"{candidate.agent}: {str(message or f'HTTP {code}')[:200]}")
    choices = data.get("choices")
    message = choices[0].get("message") if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    answer = re.sub(r"^\s*<think>.*?</think>\s*", "", content, flags=re.DOTALL).strip() if isinstance(content, str) else ""
    if not answer:
        raise plugin_ai.AskError(f"{candidate.agent} gave an empty answer")
    used, usage = data.get("usage"), None
    if isinstance(used, dict):
        def count(value):
            return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
        details = used.get("prompt_tokens_details")
        cached = count(details.get("cached_tokens")) if isinstance(details, dict) else 0
        usage = plugin_ai.Usage(max(0, count(used.get("prompt_tokens")) - cached), cached,
                                count(used.get("completion_tokens")), cost=0.0)
    return answer, usage


def label(candidate: Candidate, runtime_name: str = "") -> str:
    """The server, the address the send goes to, and the model: "llama.cpp at 127.0.0.1:8080 · gemma"."""
    return f"{runtime_name or candidate.agent} at {candidate.address} · {candidate.model}"


# --- a provider's address, as an agent's settings name it (projects_controller) ---------------------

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
