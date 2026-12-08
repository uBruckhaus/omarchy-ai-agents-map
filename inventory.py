"""The AI setup around the agents: local LLM runtimes and the models they
serve, MCP servers and skills, and which agent uses what.

Everything is read from the file system and /proc (this user's processes
only), size- and count-capped; nothing is started and no request is sent.
Only names, model ids, folders and local addresses are taken from config
files: never environment values, headers, tokens or keys.
"""

import os
import re
import shutil
import threading
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import agent_details as ad
import gpu_usage
import harnesses
import mcp_ctl
import providers
import skills_ctl
import ai_core
import scan_budget

HOME = Path.home()
MAX_ITEMS = 500          # models, skills or servers listed per source
MAX_PROCS = 4000
MAX_CMDLINE = 64 * 1024
MAX_ENVIRON = 256 * 1024
NAME_RE = re.compile(r"[\w.@:+/ -]{1,120}")


@dataclass
class Runtime:
    key: str                 # "llamacpp", "ollama", "lmstudio", "vllm", "jan", "koboldcpp", "strata"
    name: str
    installed: bool = False
    running: bool = False
    service: str = ""        # the user service that starts it, if any
    address: str = ""        # host:port it serves on
    models_dir: str = ""
    models: list = field(default_factory=list)
    agents: list = field(default_factory=list)   # agents with a provider pointing at it
    active_agents: list = field(default_factory=list)   # of those, the ones using it now (their model is here)
    server_off: bool = False  # the app runs but its API server does not (LM Studio without `lms server start`)
    # The absolute paths of the model files it serves outside models_dir, where its scan knows them
    # (llama.cpp's -m and models.ini, KoboldCpp's model, vLLM's served file): a reused folder compares
    # them by file identity.
    model_files: list = field(default_factory=list, repr=False, compare=False)


@dataclass
class McpServer:
    name: str
    kind: str = ""           # "command" or "url"
    target: str = ""         # command name / package, or the URL's host
    agents: list = field(default_factory=list)
    id: str = ""             # the map's id: the name, or name~2 for another server of that name
    identity: str = field(default="", repr=False, compare=False)   # mcp_ctl.identity_hash, not shown
    library: str = field(default="", repr=False, compare=False)    # its key in mcp_library, not shown

    def __post_init__(self):
        self.id = self.id or self.name


@dataclass
class SkillSet:
    path: str                # where the skills really live (~ for home)
    skills: list = field(default_factory=list)
    agents: list = field(default_factory=list)


@dataclass
class Inventory:
    runtimes: list = field(default_factory=list)
    mcp: list = field(default_factory=list)
    skill_sets: list = field(default_factory=list)
    agent_mcp: dict = field(default_factory=dict)      # command -> [server names]
    agent_skills: dict = field(default_factory=dict)   # command -> [skill set paths]
    agent_tools: dict = field(default_factory=dict)    # command -> [built-in tool names], where configured
    model_folders: list = field(default_factory=list)  # reused model folders no runtime lists: (path, [models])


def address_port(address: str):
    """The port of a runtime's address ("127.0.0.1:9090", "http://host:9090/"), or None."""
    found = re.search(r":(\d{1,5})/?$", (address or "").strip())
    return int(found.group(1)) if found else None


def local_runtime(provider, runtimes):
    """The runtime a local provider points at: the installed one detected on its configured port,
    else the one whose usual port it is (provider.runtime, from the facts) while its address is
    unknown or that port. One detected on another port is not there: the endpoint is stale
    (moved_runtime)."""
    if not provider.local:
        return None
    port = getattr(provider, "port", None)
    usual = next((rt for rt in runtimes if rt.name == provider.runtime), None)
    if port is not None:
        # Two local LLMs may share a usual port (Strata and llama.cpp: 8080): the one the provider
        # names wins, else the first one detected there.
        here = [rt for rt in runtimes if rt.installed and address_port(rt.address) == port]
        if here:
            return usual if usual in here else here[0]
    return None if usual is None or _moved(usual, port) else usual


def moved_runtime(provider, runtimes):
    """The runtime whose usual port a local provider has, while it was detected on another one
    (llama.cpp on 9090, the agent still set to 8080): a broken line to it, not a working one."""
    if not provider.local or local_runtime(provider, runtimes) is not None:
        return None
    usual = next((rt for rt in runtimes if rt.name == provider.runtime), None)
    port = getattr(provider, "port", None)
    return usual if usual is not None and usual.installed and _moved(usual, port) else None


def _moved(rt, port) -> bool:
    at = address_port(rt.address)
    return port is not None and at is not None and at != port


def tilde(path) -> str:
    text = str(path)
    home = str(HOME)
    return "~" + text[len(home):] if text == home or text.startswith(home + "/") else text


def clean(name) -> str:
    return name.strip()[:120] if isinstance(name, str) and NAME_RE.fullmatch(name.strip() or "-") else ""


# --- processes ---------------------------------------------------------------------

def _read_bytes(path: Path, limit: int) -> bytes:
    try:
        with open(path, "rb") as handle:
            return handle.read(limit)
    except OSError:
        return b""


def own_processes() -> list[tuple[int, str, list[str]]]:
    """(pid, comm, argv) of this user's processes."""
    found, uid = [], os.getuid()
    try:
        # Tests name their own processes there, as for the Dart core.
        root = os.environ.get("AI_AGENTS_MAP_SCAN_PROC") or "/proc"
        pids = [int(p) for p in os.listdir(root) if p.isdigit()][:MAX_PROCS]
    except OSError:
        return found
    for pid in pids:
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
        except OSError:
            continue
        comm = _read_bytes(Path(f"/proc/{pid}/comm"), 64).decode("utf-8", "replace").strip()
        argv = [a.decode("utf-8", "replace") for a in _read_bytes(Path(f"/proc/{pid}/cmdline"), MAX_CMDLINE).split(b"\0") if a]
        found.append((pid, comm, argv))
    return found


def process_env(pid: int, names: tuple[str, ...]) -> dict:
    """Only the named variables from a process of this user."""
    values = {}
    for item in _read_bytes(Path(f"/proc/{pid}/environ"), MAX_ENVIRON).split(b"\0"):
        key, _sep, value = item.partition(b"=")
        name = key.decode("utf-8", "replace")
        if name in names:
            values[name] = value.decode("utf-8", "replace")[:4096]
    return values


def parent_pid(pid: int) -> int:
    fields = _read_bytes(Path(f"/proc/{pid}/stat"), 1024).decode("utf-8", "replace").rpartition(")")[2].split()
    return int(fields[1]) if len(fields) > 1 and fields[1].isdigit() else 0


def arg_value(argv: list[str], *flags: str) -> str:
    for i, arg in enumerate(argv):
        for flag in flags:
            if arg == flag and i + 1 < len(argv):
                return argv[i + 1]
            if arg.startswith(flag + "="):
                return arg.split("=", 1)[1]
    return ""


# --- user services -------------------------------------------------------------------

def unit_files() -> list[Path]:
    root = HOME / ".config/systemd/user"
    try:
        return [p for p in listing_budget().entries(root, 2000) if p.suffix == ".service" and p.is_file()][:200]
    except OSError:
        return []


def unit_named(name: str) -> tuple[str, dict]:
    """A user service AI Agents Map's installer wrote under its own name (jan,
    koboldcpp: their ExecStart is a shell line or a program named otherwise),
    and the variables its EnvironmentFile= sets."""
    unit = HOME / ".config/systemd/user" / f"{name}.service"
    text = ad._read(unit) or ""
    if not text:
        return "", {}
    env = {}
    for line in re.findall(r"^EnvironmentFile=-?(.+)$", text, re.MULTILINE)[:10]:
        path = Path(os.path.expanduser(line.strip().replace("%h", str(HOME))))
        for key, value in re.findall(r"^\s*([A-Z_][A-Z0-9_]*)=(.*)$", ad._read(path) or "", re.MULTILINE):
            env[key] = value.strip().strip("'\"")
    return name, env


def unit_for(binary: str) -> tuple[str, dict]:
    """The user service whose ExecStart runs `binary`, and the variables its
    Environment= and EnvironmentFile= lines set (only names we ask for later)."""
    for unit in unit_files():
        text = ad._read(unit) or ""
        drop_in = unit.with_name(unit.name + ".d")
        try:
            for extra in [p for p in listing_budget().entries(drop_in, 200) if p.suffix == ".conf"][:20]:
                text += "\n" + (ad._read(extra) or "")
        except OSError:
            pass
        # The program may be in double quotes (our installers write it so, see
        # install_ctl.unit_path) and may carry systemd's -@:+! prefixes.
        exec_lines = re.findall(r'^ExecStart=[-@:+!]*"?\S*?([^/\s"]+)"?(?:\s|$)', text, re.MULTILINE)
        if binary not in exec_lines:
            continue
        env = {}
        for line in re.findall(r"^EnvironmentFile=-?(.+)$", text, re.MULTILINE)[:10]:
            path = Path(os.path.expanduser(line.strip().replace("%h", str(HOME))))
            for key, value in re.findall(r"^\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)=(.*)$", ad._read(path) or "", re.MULTILINE):
                env[key] = value.strip().strip("'\"")
        for line in re.findall(r"^Environment=(.+)$", text, re.MULTILINE)[:20]:
            for key, value in re.findall(r'"?([A-Z_][A-Z0-9_]*)=([^"\s]*)"?', line):
                env[key] = value
        return unit.stem, env
    return "", {}


# --- runtimes -------------------------------------------------------------------------

def gguf_names(folder: Path) -> list[str]:
    """Model names in a folder of GGUF files (or symlinks to them), one level deep."""
    return list(dict.fromkeys(p.name[:-5] for p in gguf_files(folder)))[:MAX_ITEMS]


def gguf_files(folder: Path) -> list[Path]:
    """The GGUF files of a folder (or symlinks to them), one level deep: regular files only (a FIFO
    or device with a .gguf name is not a model), listed within one scan budget."""
    found = []
    budget = listing_budget()
    try:
        entries = budget.entries(folder, MAX_ITEMS * 2)
    except OSError:
        return found

    def model(path: Path) -> bool:
        name = path.name.lower()
        return name.endswith(".gguf") and not name.startswith("mmproj") and path.is_file()

    for entry in entries:
        if len(found) >= MAX_ITEMS * 2:
            break
        if model(entry):
            found.append(entry)
        elif entry.is_dir() and not entry.name.startswith("."):
            try:
                inner = [p for p in budget.entries(entry, 50) if model(p)]
            except OSError:
                inner = []
            found.extend(inner)
    return found


def _strip_ini_comment(raw: str) -> str:
    """Strip a whitespace-prefixed #/; comment outside quotes, then outer quotes."""
    quote = None
    for index, char in enumerate(raw):
        if char in ('"', "'"):
            quote = None if quote == char else char if quote is None else quote
        elif char in "#;" and quote is None and (index == 0 or raw[index - 1].isspace()):
            raw = raw[:index]
            break
    return raw.strip().strip("\"'")


def preset_models(path: Path, base: Path | None = None) -> list[str]:
    """Model sections of a llama.cpp router preset file (`models.ini`, Jan's
    `router.preset.ini`) whose `model = <path>` points to an existing file.
    Sections without `model =` are per-model tuning for files in `--models-dir`
    (listed by `gguf_names` when present), not standalone models."""
    text = ad._read(path) or ""
    found, current, probes = [], None, 0
    max_probes = MAX_ITEMS * 4
    for line in text.splitlines():
        header = re.match(r"^\s*\[([^\]\n]{1,120})\]\s*(?:[;#].*)?$", line)
        if header:
            current = header.group(1)
            continue
        if not current or current == "*" or current in found:
            continue
        pair = re.match(r"^\s*model\s*=\s*(.*?)\s*$", line)
        if not pair:
            continue
        raw = _strip_ini_comment(pair.group(1).strip())
        if not raw:
            continue
        if raw == "~":
            target = HOME
        elif raw.startswith("~/"):
            target = HOME / raw[2:]
        elif raw.startswith("~"):
            continue
        else:
            target = Path(raw)
        if not target.is_absolute():
            if base is None:
                continue
            target = base / target
        if probes >= max_probes:
            break
        probes += 1
        try:
            exists = target.is_file()
        except OSError:
            exists = False
        if exists:
            found.append(current)
            if len(found) >= MAX_ITEMS:
                break
    return found


def llama_presets(folder: Path | None = None) -> list[str]:
    """Model sections of llama.cpp's router presets (~/.config/llama.cpp/models.ini) backed by an existing file."""
    return preset_models(HOME / ".config/llama.cpp/models.ini", folder)


def absolute_files(paths) -> list[str]:
    """Model paths as files of this PC: `~` expanded, relative ones dropped."""
    found = (os.path.normpath(os.path.expanduser(p.strip())) for p in paths if isinstance(p, str))
    return list(dict.fromkeys(p for p in found if os.path.isabs(p)))[:MAX_ITEMS]


def preset_files(path: Path) -> list[str]:
    """The `model = <path>` files of a preset file's sections (llama.cpp's models.ini), absolute."""
    text = ad._read(path) or ""
    return absolute_files(re.findall(r'^\s*model\s*=\s*"?([^"\n]+?)"?\s*$', text, re.MULTILINE))


def llama_context() -> dict:
    """Context size per llama.cpp router preset (ctx-size in models.ini)."""
    text = ad._read(HOME / ".config/llama.cpp/models.ini") or ""
    sizes = {}
    for name, body in re.findall(r"^\[([^\]\n]{1,120})\]\n((?:(?!\[).*\n?)*)", text, re.MULTILINE):
        match = re.search(r"^\s*ctx-size\s*=\s*(\d{1,8})", body, re.MULTILINE)
        if match and name != "*":
            sizes[name] = int(match.group(1))
    return sizes


def llamacpp(processes) -> Runtime:
    rt = Runtime("llamacpp", "llama.cpp", installed=bool(shutil.which("llama-server")))
    rt.service, env = unit_for("llama-server")
    models, folder, served = [], "", []
    # LM Studio's engines are called llama-server too (~/.lmstudio/extensions/backends/…).
    processes = [(pid, comm, argv) for pid, comm, argv in processes
                 if comm != "llama-server" or not argv or "/.lmstudio/" not in argv[0]]
    servers = {pid for pid, comm, _argv in processes if comm == "llama-server"}
    for pid, comm, argv in processes:
        if comm != "llama-server":
            continue
        if parent_pid(pid) in servers:
            rt.running = rt.installed = True
            continue       # a model the router started on a port of its own: the router is the address
        rt.running = rt.installed = True
        penv = process_env(pid, ("LLAMA_ARG_MODELS_DIR", "LLAMA_MODELS_DIR", "LLAMA_ARG_MODEL",
                                 "LLAMA_ARG_HOST", "LLAMA_ARG_PORT", "LLAMA_PORT", "LLAMA_HOST"))
        env = {**env, **penv}
        model = arg_value(argv, "-m", "--model")
        if model:
            models.append(Path(model).name.removesuffix(".gguf"))
            served.append(model)
        folder = arg_value(argv, "--models-dir") or folder
        host = arg_value(argv, "--host") or env.get("LLAMA_ARG_HOST") or env.get("LLAMA_HOST") or "127.0.0.1"
        port = arg_value(argv, "--port") or env.get("LLAMA_ARG_PORT") or env.get("LLAMA_PORT") or "8080"
        rt.address = f"{host}:{port}"
    folder = folder or env.get("LLAMA_ARG_MODELS_DIR") or env.get("LLAMA_MODELS_DIR") or ""
    if not rt.address and (env.get("LLAMA_PORT") or env.get("LLAMA_ARG_PORT")):
        rt.address = f"{env.get('LLAMA_HOST') or env.get('LLAMA_ARG_HOST') or '127.0.0.1'}:" \
                     f"{env.get('LLAMA_PORT') or env.get('LLAMA_ARG_PORT')}"
    models_root = Path(os.path.expanduser(folder)) if folder else None
    if models_root is not None:
        rt.models_dir = tilde(folder)
        models += gguf_names(models_root)
    models += llama_presets(models_root)
    models += gguf_names(HOME / ".cache/llama.cpp")
    rt.models = dedupe_models(models)
    rt.model_files = absolute_files([*served, *([env["LLAMA_ARG_MODEL"]] if env.get("LLAMA_ARG_MODEL") else []),
                                     *preset_files(HOME / ".config/llama.cpp/models.ini"),
                                     *map(str, gguf_files(HOME / ".cache/llama.cpp"))])
    rt.installed = rt.installed or bool(rt.service)
    return rt


def dedupe_models(names: list[str]) -> list[str]:
    """One entry per model, whatever the spelling ("Qwen3.8-27B-Q4_K_M" and a
    preset "qwen3.8-27b-q4_k_m" are the same)."""
    seen, out = set(), []
    for name in names:
        name = clean(name)
        key = name.lower()
        if name and key not in seen:
            seen.add(key)
            out.append(name)
    return out[:MAX_ITEMS]


OLLAMA_HOSTS = ("registry.ollama.ai", "ollama.com")    # the default registry: no host in the name


def ollama_models(root: Path) -> list[str]:
    """name:tag for every manifest (registry.ollama.ai/library/<name>/<tag>; other
    registries keep their path). Newer Ollama keeps new pulls in manifests-v2
    (ollama.com/library/<name>/<tag>), older ones stay in manifests."""
    names = []
    budget = listing_budget()          # all stores and levels together
    for store in ("manifests", "manifests-v2"):
        try:
            hosts = budget.entries(root / store, 20)
        except OSError:
            continue
        for host in hosts:
            try:
                for owner in budget.entries(host, 200):
                    for model in budget.entries(owner, MAX_ITEMS):
                        for tag in budget.entries(model, 50):
                            prefix = "" if host.name in OLLAMA_HOSTS and owner.name == "library" \
                                else f"{owner.name}/" if host.name in OLLAMA_HOSTS else f"{host.name}/{owner.name}/"
                            name = f"{prefix}{model.name}:{tag.name}"
                            if name not in names:
                                names.append(name)
                            if len(names) >= MAX_ITEMS:
                                return names
            except OSError:
                continue
    return names


def ollama(processes) -> Runtime:
    rt = Runtime("ollama", "Ollama", installed=bool(shutil.which("ollama")))
    rt.service, env = unit_for("ollama")
    for pid, comm, argv in processes:
        if comm == "ollama" and "serve" in argv[1:3]:
            rt.running = rt.installed = True
            env = {**env, **process_env(pid, ("OLLAMA_MODELS", "OLLAMA_HOST"))}
    rt.address = env.get("OLLAMA_HOST") or "127.0.0.1:11434"
    folder = env.get("OLLAMA_MODELS") or ""
    candidates = [Path(os.path.expanduser(folder))] if folder else []
    candidates += [HOME / ".ollama/models", Path("/var/lib/ollama/.ollama/models"), Path("/var/lib/ollama")]
    for path in candidates:
        if (path / "manifests").is_dir() or (path / "manifests-v2").is_dir():
            rt.models_dir = tilde(path)
            rt.models = ollama_models(path)
            break
    rt.installed = rt.installed or bool(rt.service)
    return rt


def has_model_files(folder: Path, budget=None) -> bool:
    try:
        return any(p.suffix.lower() in (".gguf", ".safetensors") for p in (budget or listing_budget()).entries(folder, 200))
    except OSError:
        return False


def lmstudio(processes) -> Runtime:
    root = HOME / ".lmstudio"
    # Its server's port, when set in the app (Developer › Settings).
    port = ad.read_json(root / ".internal/http-server-config.json").get("port")
    port = port if isinstance(port, int) and not isinstance(port, bool) and port > 0 else 1234
    rt = Runtime("lmstudio", "LM Studio", installed=root.is_dir() or bool(shutil.which("lms")),
                 address=f"127.0.0.1:{port}")
    for _pid, comm, argv in processes:
        exe = Path(argv[0]).name.lower() if argv else ""
        if comm.lower().startswith("lm studio") or comm == "lm-studio" or exe in ("lm-studio", "lm studio"):
            rt.running = True
    if rt.running:
        import models_ctl
        owners = models_ctl.loopback_listeners(port)
        rt.server_off = not owners or any(uid != os.getuid() for uid in owners)
    settings = ad.read_json(root / "settings.json")
    folder = settings.get("downloadsFolder") if isinstance(settings.get("downloadsFolder"), str) else ""
    path = Path(os.path.expanduser(folder)) if folder else root / "models"
    names = []
    budget = listing_budget()
    try:
        for publisher in budget.entries(path, 200):
            if publisher.is_dir() and not publisher.name.startswith("."):
                for repo in budget.entries(publisher, MAX_ITEMS):
                    # Only folders with model files: the downloads folder may be
                    # shared with Ollama's or llama.cpp's own.
                    if repo.is_dir() and has_model_files(repo, budget):
                        names.append(repo.name)
    except OSError:
        pass
    if names:
        rt.models_dir = tilde(path)
    # The names its API answers to ("gemma-4-12b-it-qat"), not the folder names
    # ("gemma-4-12B-it-QAT-GGUF", which LM Studio does not know).
    rt.models = dedupe_models(lmstudio_identifiers(root) or names)
    return rt


def models_stamp(runtimes) -> tuple:
    """When the places runtimes' models are listed from last changed (LM Studio's model index, each
    models folder): a different stamp means a model came or went, or LM Studio rewrote its index
    (it does so a little after it starts, which a look at the start alone can miss)."""
    paths = []
    for rt in runtimes:
        if rt.key == "lmstudio":
            paths.append(HOME / ".lmstudio/.internal/model-index-cache.json")
        if rt.key == "llamacpp":
            paths.append(HOME / ".config/llama.cpp/models.ini")
        if rt.models_dir:
            paths.append(Path(os.path.expanduser(rt.models_dir)))
    stamp = []
    for path in paths:
        try:
            stamp.append((str(path), path.stat().st_mtime_ns))
        except OSError:
            stamp.append((str(path), 0))
    return tuple(stamp)


def lmstudio_identifiers(root: Path) -> list[str]:
    """LM Studio's own model ids (defaultIdentifier) for its language models, from
    its model index (read only, size-capped). [] when there is none."""
    data = read_big_json(root / ".internal/model-index-cache.json")    # ~40 KB per model
    models = data.get("models") if isinstance(data, dict) else None
    found = []
    for entry in (models if isinstance(models, list) else [])[:MAX_ITEMS]:
        if isinstance(entry, dict) and entry.get("domain") == "llm" and isinstance(entry.get("defaultIdentifier"), str):
            # The index is LM Studio's own cache: a model moved to the trash stays in it
            # until LM Studio looks again.
            point = entry.get("entryPoint") if isinstance(entry.get("entryPoint"), dict) else {}
            if isinstance(point.get("absPath"), str) and not os.path.exists(point["absPath"]):
                continue
            name = clean(entry["defaultIdentifier"])
            if NAME_RE.fullmatch(name):
                found.append(name)
    return found


def vllm(processes) -> Runtime:
    rt = Runtime("vllm", "vLLM", installed=bool(shutil.which("vllm")), address="127.0.0.1:8000")
    # The user service AI Agents Map's installer writes (vllm.service: `vllm serve ${VLLM_MODEL}`).
    rt.service, env = unit_for("vllm")
    rt.installed = rt.installed or bool(rt.service)
    if env.get("VLLM_MODEL") and NAME_RE.fullmatch(env["VLLM_MODEL"]):
        rt.models = [clean(env["VLLM_MODEL"])]
    served = [env["VLLM_MODEL"]] if env.get("VLLM_MODEL") else []   # a file of this PC, not a hub name
    for _pid, _comm, argv in processes:
        if len(argv) > 2 and Path(argv[0]).name.startswith(("vllm", "python")) and "serve" in argv[1:3] \
                and any(Path(a).name == "vllm" for a in argv[:2]):
            rt.running = rt.installed = True
            index = argv.index("serve")
            if index + 1 < len(argv) and not argv[index + 1].startswith("-"):
                rt.models = [clean(argv[index + 1])]
                served.append(argv[index + 1])
            served.append(arg_value(argv, "--model"))
            port = arg_value(argv, "--port")
            if port:
                rt.address = f"127.0.0.1:{port}"
    rt.model_files = absolute_files(served)
    return rt


JAN_ROOT = HOME / ".local/share/Jan"          # Jan's app data (settings.json, data/)
JAN_PORT = 6767                               # the port `jan serve` uses; Jan's own app serves on 1337


def jan_data_folder(root: Path | None = None) -> Path:
    """Jan's data folder: settings.json's data_folder (absolute, or relative to
    the app data folder), else <app data>/data."""
    root = root or JAN_ROOT
    value = ad.read_json(root / "settings.json").get("data_folder")
    if isinstance(value, str) and value.strip():
        path = Path(os.path.expanduser(value.strip()))
        return path if path.is_absolute() else root / path
    return root / "data"


def jan_preset(root: Path | None = None) -> Path:
    return jan_data_folder(root) / "llamacpp/router.preset.ini"


def jan_model_ids(models: Path) -> list[str]:
    """Model ids: folders under llamacpp/models holding a model.yml (ids may
    have one slash: "janhq/Jan-v3-4B-gguf")."""
    found = []
    budget = listing_budget()
    try:
        entries = budget.entries(models, MAX_ITEMS)
    except OSError:
        return found
    for entry in entries:
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        if (entry / "model.yml").is_file():
            found.append(entry.name)
            continue
        try:
            found += [f"{entry.name}/{inner.name}" for inner in budget.entries(entry, 100)
                      if inner.is_dir() and (inner / "model.yml").is_file()]
        except OSError:
            continue
    return found[:MAX_ITEMS]


def jan(processes) -> Runtime:
    """Jan's engine (jan-llama-worker, a llama.cpp router) run headless as the
    user service jan.service on JAN_PORT, serving the models of Jan's data folder."""
    rt = Runtime("jan", "Jan")
    rt.service, _env = unit_named("jan")
    rt.installed = bool(rt.service) or JAN_ROOT.is_dir() or bool(shutil.which("jan"))
    # The port its service starts the engine on, else the usual one.
    unit = ad._read(HOME / ".config/systemd/user/jan.service") or "" if rt.service else ""
    found = re.search(r"--port[= ]+(\d{1,5})\b", unit)
    port = found.group(1) if found else None
    for _pid, comm, argv in processes:
        if comm == "jan-llama-worke" or (argv and Path(argv[0]).name == "jan-llama-worker"):
            rt.installed = True
            # The router (it has a preset; a model's own worker has none) on whatever port it was started.
            at = arg_value(argv, "--port")
            if re.fullmatch(r"\d{1,5}", at) and (at == (port or str(JAN_PORT)) or arg_value(argv, "--preset")):
                rt.running = True
                port = at
    rt.address = f"127.0.0.1:{port or JAN_PORT}"
    data = jan_data_folder()
    preset = data / "llamacpp/router.preset.ini"
    names = preset_models(preset, data)
    models = data / "llamacpp/models"
    names += jan_model_ids(models)
    if models.is_dir():
        rt.models_dir = tilde(models)
    rt.models = dedupe_models(names)
    return rt


KOBOLD_CONFIGS = HOME / ".config/koboldcpp/models"     # one .kcpps per model: the router's model ids
KOBOLD_ENV = HOME / ".config/koboldcpp/server.env"


def koboldcpp(processes) -> Runtime:
    """KoboldCpp in router mode (koboldcpp.service): every .kcpps in
    KOBOLD_CONFIGS is a model id, loaded on the first request naming it."""
    rt = Runtime("koboldcpp", "KoboldCpp", address="127.0.0.1:5001")
    rt.service, env = unit_named("koboldcpp")
    rt.installed = bool(rt.service) or bool(shutil.which("koboldcpp"))
    served = []
    for _pid, comm, argv in processes:
        if comm == "koboldcpp" or (argv and Path(argv[0]).name.startswith("koboldcpp")):
            rt.running = rt.installed = True
            served.append(arg_value(argv, "--model", "--model_param"))
            port = arg_value(argv, "--port")
            if gpu_usage.port_number(port):
                rt.address = f"127.0.0.1:{port}"
    folder = env.get("KOBOLDCPP_MODELS") or ""
    if folder:
        rt.models_dir = tilde(folder)
    try:
        configs = [p.name for p in listing_budget().entries(KOBOLD_CONFIGS, MAX_ITEMS * 4) if p.suffix == ".kcpps"][:MAX_ITEMS]
    except OSError:
        configs = []
    rt.models = dedupe_models(configs)
    for name in configs:      # each .kcpps names its model file (model_param, or model)
        config = ad.read_json(KOBOLD_CONFIGS / name)
        for key in ("model_param", "model"):
            value = config.get(key)
            served += [v for v in (value if isinstance(value, list) else [value]) if isinstance(v, str) and v]
    rt.model_files = absolute_files(served)
    return rt


def strata(processes) -> Runtime:
    """Strata (provider_strata): its CLI, its server process (`… -m serve.server`, the port from its
    run config), its run configs as models; while it is off, the port of the launch preset used last."""
    import provider_strata as ps
    rt = Runtime("strata", "Strata", installed=ps.strata_binary() is not None)
    port = 0
    for _pid, _comm, argv in processes:
        if ps.is_server(argv):
            rt.running = rt.installed = True
            port = port or ps.server_port(argv)
    rt.address = f"127.0.0.1:{port or ps.last_preset()[1] or ps.DEFAULT_PORT}"
    names = ps.model_ids()
    if names:
        rt.models_dir = tilde(ps.install_dir())
    rt.models = dedupe_models(names)
    return rt


# --- MCP servers -----------------------------------------------------------------------

LAUNCHERS = {"npx", "bunx", "uvx", "pnpx", "pipx", "dlx", "docker", "podman", "node", "python", "python3", "uv", "bun"}


def server_target(entry: dict) -> tuple[str, str]:
    """("command", what runs) or ("url", host); never env, headers or args with values."""
    url = entry.get("url") or entry.get("httpUrl") or entry.get("serverUrl")
    if isinstance(url, str) and url:
        try:
            return "url", urlparse(url).hostname or ""
        except ValueError:
            return "url", ""
    command = entry.get("command")
    args = entry.get("args") if isinstance(entry.get("args"), list) else []
    if isinstance(command, list):           # opencode: "command": ["npx", "-y", "pkg"]
        command, args = (command[0] if command else ""), command[1:]
    if not isinstance(command, str) or not command:
        return "", ""
    name = Path(command).name
    if name in LAUNCHERS:
        for arg in args[:10]:
            if not isinstance(arg, str) or not arg:
                continue
            if arg.startswith('-'):
                if arg not in ('-y', '--yes', '-m', '--quiet'):
                    break
                continue
            if '=' in arg or '://' in arg:
                break
            return "command", f"{name} {Path(arg).name if arg.startswith('/') else arg}"[:80]
    return "command", name[:80]


def servers_in(mapping) -> list[tuple[str, str, str, str]]:
    """(name, kind, short target to show, mcp_ctl.identity_hash) of each server in use."""
    found = []
    if isinstance(mapping, dict):
        for name, entry in list(mapping.items())[:100]:
            if isinstance(entry, dict) and clean(name):
                if entry.get("disabled") is True or entry.get("enabled") is False:
                    continue
                kind, target = server_target(entry)
                found.append((clean(name), kind, target, mcp_ctl.identity_hash(entry)))
    return found


def mcp_for(command: str) -> list[tuple[str, str, str, str]]:
    found = servers_in(mcp_ctl.raw_entries(command))
    harness = harnesses.get(command)
    spec = harness.mcp if harness is not None else None
    if not found and spec is not None and spec.format == "yaml" and spec.path:
        # Without PyYAML: at least the names under its key.
        text = ad._read(Path(os.path.expanduser(spec.path))) or ""
        block = re.search(rf"^{re.escape(spec.key)}:[ \t]*\n((?:[ \t]+.*\n?|\n)+)", text, re.MULTILINE)
        names = re.findall(r"^  ([A-Za-z0-9_.-]{1,64}):", block.group(1), re.MULTILINE) if block else []
        return [(n, "", "", mcp_ctl.identity_hash(None)) for n in names[:100]]
    return found


def read_big_json(path: Path) -> dict:
    """~/.claude.json grows with projects: allow more than the usual cap."""
    try:
        if path.stat().st_size > 8 * 1024 * 1024:
            return {}
        import json
        data = json.loads(ai_core.read_whole(path, 8 * 1024 * 1024).decode("utf-8", "replace"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# --- skills -----------------------------------------------------------------------------

def skill_dirs(command: str) -> list[Path]:
    """The folders the agent reads skills from (skills_ctl knows them per agent)."""
    return skills_ctl.skill_dirs(command)


def skills_in(folder: Path, depth: int = 0) -> list[tuple[Path, Path]]:
    """(skill folder, the set it belongs to) for every folder holding a
    SKILL.md. A linked skill belongs to where it really lives; Hermes's
    category folders count as one set."""
    found = []
    try:
        entries = listing_budget().entries(folder, MAX_ITEMS)
    except OSError:
        return found
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        if (entry / "SKILL.md").is_file():
            try:
                home = entry.resolve().parent if entry.is_symlink() else folder
            except OSError:
                continue
            found.append((entry, home))
        elif depth == 0:
            found.extend((skill, home if skill.is_symlink() else folder)
                         for skill, home in skills_in(entry, 1))
    return found[:MAX_ITEMS]


# --- all together -----------------------------------------------------------------------

def add_server(servers: dict, name: str, kind: str, target: str, identity: str = "") -> McpServer:
    """The server of that name and identity (mcp_ctl.identity_hash: its transport and
    whole address, or its command and arguments); another of the same name gets the
    id name~2, …. kind and target only show it."""
    ident, n = name, 2
    while ident in servers and servers[ident].identity != identity:
        ident, n = f"{name}~{n}", n + 1
    return servers.setdefault(ident, McpServer(name, kind, target, id=ident, identity=identity))


def reused_folders(runtimes, folders) -> list:
    """Reused model folders (settings model_folders): (path, [models]), each file unless an installed
    runtime serves that same file (its models folder, a file it serves by path, or the same file reached
    another way). A file of
    the same model name elsewhere (another quantization) stays."""
    def identity(path):
        try:
            info = os.stat(path)
        except OSError:
            return None
        return info.st_dev, info.st_ino

    served = {os.path.realpath(os.path.expanduser(rt.models_dir))
              for rt in runtimes if rt.installed and rt.models_dir}
    # Its folder's files, and those it serves by their own path (llama.cpp -m, models.ini, KoboldCpp,
    # vLLM), compared by device and inode.
    served_files = ({identity(f) for d in served for f in gguf_files(Path(d))}
                    | {identity(f) for rt in runtimes if rt.installed for f in rt.model_files}) - {None}
    found = []
    for folder in list(folders)[:50]:
        path = Path(os.path.expanduser(folder))
        if os.path.realpath(path) in served:
            continue
        models = list(dict.fromkeys(f.name[:-5] for f in gguf_files(path)
                                    if identity(f) not in served_files))[:MAX_ITEMS]
        if models:
            found.append((tilde(path), models))
    return found


_SCAN = threading.local()           # the budget of the collect() running on this thread


def listing_budget():
    """The budget for one listing: collect()'s shared one (it may run on GTK's main loop, so all its
    folder listings together get COLLECT_VISITS entries and COLLECT_SECONDS), else a small one."""
    budget = getattr(_SCAN, "budget", None)
    return budget if budget is not None else scan_budget.Budget(visits=COLLECT_VISITS, seconds=COLLECT_SECONDS)


COLLECT_VISITS = 20_000
COLLECT_SECONDS = 1.5


def collect(agent_list, *, remember: bool = True, model_folders=()) -> Inventory:
    outer = getattr(_SCAN, "budget", None)
    if outer is None:
        _SCAN.budget = scan_budget.Budget(visits=COLLECT_VISITS, seconds=COLLECT_SECONDS)
    try:
        return _collect(agent_list, remember=remember, model_folders=model_folders)
    finally:
        _SCAN.budget = outer


def _collect(agent_list, *, remember: bool = True, model_folders=()) -> Inventory:
    inv = Inventory()
    processes = own_processes()
    inv.runtimes = [p.detect(processes) for p in providers.local() if p.detect is not None]
    by_port = {}
    for rt in inv.runtimes:
        port = gpu_usage.port_number(rt.address.rsplit(":", 1)[-1])
        if port:
            by_port[port] = rt

    servers: dict[str, McpServer] = {}
    sets: dict[str, SkillSet] = {}
    for agent in agent_list:
        if not agent.installed:
            continue
        command = agent.command
        # Local runtimes this agent talks to (its providers' addresses).
        info = ad.details_for(command)
        for provider in info.providers:
            rt = local_runtime(provider, inv.runtimes)
            if rt is not None:
                if command not in rt.agents:
                    rt.agents.append(command)
                if provider.active and command not in rt.active_agents:
                    rt.active_agents.append(command)
        names = []
        for name, kind, target, identity in mcp_for(command):
            server = add_server(servers, name, kind, target, identity)
            if command not in server.agents:
                server.agents.append(command)
            names.append(name)
        inv.agent_mcp[command] = names
        paths = []
        for folder in skill_dirs(command):
            for skill, root in skills_in(folder):
                key = tilde(root)
                entry = sets.setdefault(key, SkillSet(key))
                if skill.name not in entry.skills:
                    entry.skills.append(skill.name)
                if command not in entry.agents:
                    entry.agents.append(command)
                if key not in paths:
                    paths.append(key)
        inv.agent_skills[command] = paths
        harness = harnesses.get(command)
        setting = harness.tools_setting if harness is not None else ()
        tools = ad.read_json(Path(os.path.expanduser(setting[0]))).get(setting[1]) if setting else None
        if isinstance(tools, list):
            inv.agent_tools[command] = [clean(t) for t in tools[:50] if clean(t)]
    # Local LLMs with MCP servers of their own (their chat uses them, e.g. LM Studio).
    for key in mcp_ctl.llm_clients():
        for name, kind, target, identity in servers_in(mcp_ctl.raw_entries(key)):
            server = add_server(servers, name, kind, target, identity)
            if key not in server.agents:
                server.agents.append(key)
    # The servers AI Agents Map knows: remember what is in use (every server of a name),
    # list the rest too (no agents).
    import mcp_library
    used = {}
    for ident, server in servers.items():
        _source, entry = mcp_ctl.entry_from(server.agents, server.name)
        used[ident] = entry
    if remember:
        try:
            mcp_library.remember(used)
        except OSError:
            pass
    for key, entry in mcp_library.load().items():
        name, identity = mcp_ctl.base_name(key), mcp_ctl.identity_hash(entry)
        same = next((s for s in servers.values() if s.name == name and s.identity == identity), None)
        if same is not None:              # in use, or listed twice: the server it is kept for
            same.library = same.library or key
            continue
        ident, n = key, 2
        while ident in servers:
            ident, n = f"{name}~{n}", n + 1
        if entry["transport"] == "stdio":
            kind, target = server_target({"command": entry["command"], "args": entry["args"]})
        else:
            kind, target = server_target({"url": entry["url"]})
        servers[ident] = McpServer(name, kind, target, id=ident, identity=identity, library=key)
    inv.mcp = sorted(servers.values(), key=lambda s: s.id.lower())
    inv.model_folders = reused_folders(inv.runtimes, model_folders)
    inv.skill_sets = sorted(sets.values(), key=lambda s: (-len(s.agents), s.path))
    for skill_set in inv.skill_sets:
        skill_set.skills.sort(key=str.lower)
    return inv
