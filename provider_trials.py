"""Read-only setup observations and one-use, reviewed agent trials."""
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import agents
import ai_core
import first_agent
import harnesses
from llama_tune import trusted

LEVELS = {"quick": "low", "normal": "medium", "deep": "high"}
ONLINE = {"codex", "claude", "agy"}
LOCAL_CLI = {"codex", "claude"}
FOLLOW_UP = {"pi", "omp", "hermes", "openclaw"}
SCENARIO = FOLLOW_UP | {"opencode", "dsh"}
DESKTOP_AGENTS = {"codex", "claude", "chatgpt", "claude-desktop"}
APP_RULES = {"claude": "claude-desktop"}
LOCAL_SERVER = "ollama"
BENCH_SERVER = "llamacpp"
CLIENTS = {
    "chatgpt": ("ChatGPT", "chatgpt.desktop", "https://chatgpt.com/"),
    "codex": ("Codex", "com.openai.Codex.desktop", "https://chatgpt.com/codex"),
    "claude": ("Claude", "com.anthropic.Claude.desktop", "https://claude.ai/"),
}


def desktop_entry(key, root=Path("/usr/share/applications")):
    """Only system desktop files. Dispatch with GIO, never interpret Exec here."""
    for client in ([key, "chatgpt"] if key == "codex" else [key]):
        path = root / CLIENTS[client][1]
        try:
            if not path.is_symlink() and path.is_file() and path.stat().st_uid == 0 and not path.stat().st_mode & 0o022:
                return path, client
        except OSError:
            pass
    return None, key


def diagnostics(agent, info, runtimes):
    active = [p.name for p in info.providers if p.active]
    lines = [f"Version · {agent.version or 'Unknown'}", f"Model · {info.model or 'Unknown'}",
             f"Active provider · {', '.join(active) or 'Unknown'}"]
    for field, title in (("today_sessions", "Sessions"), ("today_prompts", "Prompts"), ("today_tokens", "Tokens")):
        value = getattr(info, field, None)
        if value is not None:
            lines.append(f"{title} today · {value:,}")
    local = [r for r in runtimes if agent.command in r.active_agents]
    if local:
        lines.extend(f"{rt.name} · {'running' if rt.running else 'stopped'} · {len(rt.models)} models" for rt in local)
        if len(local) != 1 or info.model not in local[0].models:
            lines.append("Choose one installed local model in Connections before testing.")
    lines.append("Local observations only. Sign-in and connectivity have not been tested.")
    return "\n".join(lines)


def program(command):
    binary = agents.real_program(command, [agents.SPECS.get(command, command)])
    if not trusted(binary):
        raise ValueError("No trusted installed program found.")
    return os.path.realpath(binary)


def identity(path):
    st = os.stat(path)
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def trial_command(command, level):
    if command not in ONLINE or level not in LEVELS:
        raise ValueError("Unsupported test")
    harness = harnesses.get(command)
    if not harness or harness.chat_app:
        raise ValueError("Agent unavailable")
    value = LEVELS[level]
    if command == "agy":
        # The older signed adapter predates headless stream-json.
        args = ["--input-format", "stream-json", "--output-format", "stream-json", "--mode=plan", "--sandbox"]
        flags = ["--effort", value]
        data = {"event": "user", "message": {"role": "user", "content": [
            {"type": "text", "text": first_agent.TEST_PROMPT}]}}
        stdin = (json.dumps(data) + "\n").encode()
    else:
        argv = first_agent.verify_argv(command)
        stdin = first_agent.verify_input(command)
        flags = list(dict(harness.effort).get(level, ()))
        expected = ["-c", f"model_reasoning_effort={value}"] if command == "codex" else ["--effort", value]
        if (not argv or harness.ask[0] != command or not stdin or flags != expected
                or "--" in argv or "-" in argv[:-1] or any(
                    a.startswith(("--effort", "model_reasoning_effort=")) for a in argv)):
            raise ValueError("This agent cannot verify the selected effort.")
        args = argv[1:]
    end = len(args) - int(args[-1:] == ["-"])
    path = program(command)
    return [path, *args[:end], *flags, *args[end:]], stdin, identity(path)


@dataclass
class Trial:
    command: str
    level: str
    preview: tuple
    used: bool = False

    def run(self, cancel=None):
        if self.used:
            raise ValueError("Review this test again.")
        self.used = True
        if trial_command(self.command, self.level) != self.preview:
            raise ValueError("The program changed. Review the test again.")
        argv, stdin, _ = self.preview
        env = dict(os.environ, AI_AGENTS_MAP_NO_PROVIDERS="1")
        ai_core.drop_agent_session_vars(env)
        with tempfile.TemporaryDirectory(prefix="agent-test-") as work:
            output, ok = ai_core.read_bounded_output(argv, stdin=stdin, env=env, cwd=work, cancel=cancel,
                                                     max_bytes=65536, timeout=180)
        if self.command == "agy" and ok:
            for line in reversed(output.splitlines()):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("event") == "result" and not row.get("is_error"):
                    result = row.get("result")
                    if isinstance(result, dict) and result.get("status") == "SUCCESS" and result.get("response"):
                        return str(result["response"])[:600]
                    break
            raise ValueError("No result event received.")
        answer = first_agent.answer_ok(output, ok)
        if not answer:
            raise ValueError("No answer received.")
        return answer


def local_session(command, model, home):
    """Call only after a fresh owner and model check in agents.ollama_models."""
    import re
    if (command not in LOCAL_CLI or len(model) > 160 or ".." in model
            or "cloud" in model.lower() or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]*:[a-zA-Z0-9][a-zA-Z0-9_.-]*", model)):
        raise ValueError("Invalid local session")
    env = {k: os.environ[k] for k in ("PATH", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TZ") if k in os.environ}
    (home / "tmp").mkdir(mode=0o700)
    env.update(HOME=str(home), TMPDIR=str(home / "tmp"), TERM="xterm-256color", COLORTERM="truecolor",
               NO_PROXY="127.0.0.1,localhost", OLLAMA_HOST="127.0.0.1:11434", AI_AGENTS_MAP_NO_PROVIDERS="1")
    if command == "codex":
        (home / ".codex").mkdir(mode=0o700)
        env.update(CODEX_HOME=str(home / ".codex"), CODEX_OSS_BASE_URL="http://127.0.0.1:11434/v1")
        args = ["--oss", "--local-provider", "ollama", "-m", model]
    else:
        env.update(CLAUDE_CONFIG_DIR=str(home / ".claude"), CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                   ANTHROPIC_BASE_URL="http://127.0.0.1:11434", ANTHROPIC_AUTH_TOKEN="ollama", ANTHROPIC_API_KEY="")
        args = ["--bare", "--setting-sources", "user", "--strict-mcp-config", "--model", model]
    binary = program(command)
    # Account switchers restore a personal profile. Use the packaged CLI directly.
    if "/omarchy/agent-accounts/" in binary:
        binary = f"/usr/bin/{command}"
        if not trusted(binary):
            raise ValueError("Install the standalone CLI before starting a private session.")
    return [binary, *args], [f"{k}={v}" for k, v in env.items()]


def scores(result):
    if result.get("refused"):
        return f"Test unavailable · {result['refused']}"
    lines = []
    for field, title in (("direct", "Model"), ("agent_run", "Agent"), ("file_run", "File reading")):
        row = result.get(field)
        if isinstance(row, dict):
            lines.append(f"{title} · {'correct' if row.get('correct') else 'unverified'} · {row.get('ms', '?')} ms")
    if "documents_passed" in result:
        lines.append("All three document sizes passed" if result["documents_passed"] else "Some documents failed")
    for row in result.get("samples", []) + result.get("models", []) + result.get("skipped", []):
        lines.append(" · ".join(f"{label} {row[key]}" for key, label in
                     (("ctx", "Context"), ("ubatch", "Physical batch"), ("tg", "Tokens/s"), ("reason", ""))
                     if key in row))
    if result.get("advice"):
        lines.append(f"Check · {result['advice']}")
    return "\n".join(filter(None, lines)) or "No verified result."


def mise_plan(command, repair):
    import re
    import install_recipes
    harness = harnesses.get(command)
    spec = agents.SPECS.get(command, command)
    root = agents._mise_data(os.environ)
    folder = agents.mise_install(spec, root)
    version = agents.mise_version(folder) if folder else ""
    if (not harness or not any(w.kind == "mise" and w.spec == spec for w in harness.install)
            or not install_recipes._safe_mise_spec(spec) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.+-]*", version)
            or ".." in version or not (folder / version).is_dir() or (folder / version).is_symlink()):
        raise ValueError("Use the original installer. The active mise version is unclear.")
    path = folder / version
    binary = program(command)
    if not Path(binary).is_relative_to(path.resolve()):
        raise ValueError("The active program is outside the selected mise version. Use its original installer.")
    manager = shutil.which("mise")
    if not manager or not os.path.isabs(manager) or not trusted(manager):
        raise ValueError("The mise executable cannot be verified.")
    manager = os.path.realpath(manager)
    argv = [manager, "--yes", "install", "--force", f"{spec}@{version}"] if repair else [manager, "--yes", "upgrade", spec]
    return argv, str(path), identity(binary), identity(manager), str(root)
