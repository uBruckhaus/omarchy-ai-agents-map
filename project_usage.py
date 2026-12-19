"""Token and USD cost extraction from structured agent / ACP assignment output."""

from __future__ import annotations

import json
import math
import os
import stat
import subprocess

import plugin_costs

MAX_LINE_SCAN = 2000


def _non_neg_int(value) -> int:
    if type(value) is int and 0 <= value < 10 ** 12:
        return value
    return 0


def _non_neg_float(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        f = float(value)
        if math.isfinite(f) and 0.0 <= f < 1_000_000.0:
            return f
    return None


def estimate_cost_usd(model: str | None, *, input_tokens: int, output_tokens: int,
                      cached_tokens: int = 0, cache_write_tokens: int = 0) -> float | None:
    if not isinstance(model, str) or not model.strip():
        return None
    normalized = model.strip().lower().rsplit("/", 1)[-1]
    if not normalized:
        return None
    matches = sorted((k for k in plugin_costs.PRICES if normalized.startswith(k)), key=len, reverse=True)
    if not matches:
        return None
    _provider, in_p, out_p, cache_p, write_p = plugin_costs.PRICES[matches[0]]
    total = (input_tokens * in_p + output_tokens * out_p + cached_tokens * cache_p
             + cache_write_tokens * write_p) / 1_000_000.0
    return total if math.isfinite(total) and total >= 0.0 else None


def usage_from_event(event: dict, fallback_model: str | None = None) -> dict | None:
    if not isinstance(event, dict):
        return None
    payload = event["result"] if isinstance(event.get("result"), dict) else event
    model = payload.get("model") or event.get("model") or fallback_model
    if isinstance(model, str):
        model = model.strip() or None
    else:
        model = None
    if model is None:
        mu = payload.get("modelUsage") or event.get("modelUsage")
        if isinstance(mu, dict) and mu:
            first = next(iter(mu))
            if isinstance(first, str) and first.strip():
                model = first.strip()
    cost_usd = _non_neg_float(payload.get("total_cost_usd") if payload.get("total_cost_usd") is not None
                              else payload.get("cost_usd"))
    if cost_usd is None:
        cost_usd = _non_neg_float(event.get("total_cost_usd") if event.get("total_cost_usd") is not None
                                  else event.get("cost_usd"))
    raw = (payload.get("usage") or payload.get("token_usage") or payload.get("usageMetadata")
           or payload.get("stats") or event.get("usage") or event.get("token_usage")
           or event.get("usageMetadata"))
    if isinstance(raw, dict):
        cached = _non_neg_int(
            raw.get("cache_read_input_tokens") if raw.get("cache_read_input_tokens") is not None
            else raw.get("cached_input_tokens") if raw.get("cached_input_tokens") is not None
            else raw.get("cachedContentTokenCount") if raw.get("cachedContentTokenCount") is not None
            else raw.get("cache_read_tokens") if raw.get("cache_read_tokens") is not None
            else raw.get("cached")
        )
        raw_input = _non_neg_int(
            raw.get("input_tokens") if raw.get("input_tokens") is not None
            else raw.get("prompt_tokens") if raw.get("prompt_tokens") is not None
            else raw.get("promptTokenCount") if raw.get("promptTokenCount") is not None
            else raw.get("input")
        )
        in_tokens = raw_input - cached if "cached_input_tokens" in raw and raw_input >= cached else raw_input
        cache_write = _non_neg_int(
            raw.get("cache_creation_input_tokens") if raw.get("cache_creation_input_tokens") is not None
            else raw.get("cache_write_input_tokens") if raw.get("cache_write_input_tokens") is not None
            else raw.get("cache_write_tokens")
        )
        out_tokens = _non_neg_int(
            raw.get("output_tokens") if raw.get("output_tokens") is not None
            else raw.get("completion_tokens") if raw.get("completion_tokens") is not None
            else raw.get("candidatesTokenCount") if raw.get("candidatesTokenCount") is not None
            else raw.get("output")
        )
        if in_tokens == 0 and cached == 0 and cache_write == 0 and out_tokens == 0 and cost_usd is None:
            return None
        resolved_cost = cost_usd if cost_usd is not None else estimate_cost_usd(
            model, input_tokens=in_tokens, output_tokens=out_tokens,
            cached_tokens=cached, cache_write_tokens=cache_write,
        )
        return {
            "input_tokens": in_tokens,
            "cached_tokens": cached,
            "cache_write_tokens": cache_write,
            "output_tokens": out_tokens,
            "cost_usd": round(resolved_cost, 6) if resolved_cost is not None else 0.0,
            "model": model,
            "has_cost": resolved_cost is not None,
        }
    if cost_usd is not None:
        return {
            "input_tokens": 0,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
            "cost_usd": round(cost_usd, 6),
            "model": model,
            "has_cost": True,
        }
    return None


def parse_usage(output: str, agent: str = "", fallback_model: str | None = None) -> dict:
    """Parse structured token and USD usage from JSON/JSONL assignment output."""
    if not isinstance(output, str) or not output.strip():
        return {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
    sum_in = sum_cached = sum_out = 0
    sum_cost = 0.0
    final_result: dict | None = None
    for idx, line in enumerate(output.splitlines()):
        if idx >= MAX_LINE_SCAN:
            break
        trimmed = line.strip()
        if not trimmed.startswith("{"):
            continue
        try:
            decoded = json.loads(trimmed)
        except (ValueError, RecursionError):
            continue
        if not isinstance(decoded, dict):
            continue
        parsed = usage_from_event(decoded, fallback_model=fallback_model)
        if parsed is None:
            continue
        if decoded.get("type") == "result" or decoded.get("event") == "result" or "total_cost_usd" in decoded:
            final_result = parsed
        else:
            sum_in += parsed["input_tokens"]
            sum_cached += parsed["cached_tokens"]
            sum_out += parsed["output_tokens"]
            if parsed["has_cost"]:
                sum_cost += parsed["cost_usd"]
    if final_result is not None:
        return {
            "input_tokens": final_result["input_tokens"],
            "cached_tokens": final_result["cached_tokens"],
            "output_tokens": final_result["output_tokens"],
            "cost_usd": round(final_result["cost_usd"], 6),
        }
    return {
        "input_tokens": sum_in,
        "cached_tokens": sum_cached,
        "output_tokens": sum_out,
        "cost_usd": round(sum_cost, 6),
    }


def accumulate_usage(existing_tokens: dict | None, existing_spent: float | None, delta: dict) -> tuple[dict, float]:
    """Merge assignment usage into project totals."""
    cur_t = existing_tokens if isinstance(existing_tokens, dict) else {}
    tokens = {
        "input": max(0, int(cur_t.get("input") or 0)) + max(0, int(delta.get("input_tokens") or 0)),
        "cached": max(0, int(cur_t.get("cached") or 0)) + max(0, int(delta.get("cached_tokens") or 0)),
        "output": max(0, int(cur_t.get("output") or 0)) + max(0, int(delta.get("output_tokens") or 0)),
    }
    base_spent = float(existing_spent) if isinstance(existing_spent, (int, float)) and math.isfinite(existing_spent) else 0.0
    add_cost = float(delta.get("cost_usd") or 0.0) if math.isfinite(float(delta.get("cost_usd") or 0.0)) else 0.0
    return tokens, round(max(0.0, base_spent) + max(0.0, add_cost), 6)


def _is_trusted_executable(path: str, *, check_user_prefix: str | None = None) -> bool:
    """Return True if path is a regular executable owned by us or root and not group/other-writable."""
    uid = os.geteuid()
    try:
        if check_user_prefix:
            rel = os.path.relpath(path, check_user_prefix)
            if rel.startswith(".."):
                return False
            cur = check_user_prefix
            for part in rel.split(os.sep):
                cur = os.path.join(cur, part)
                st = os.lstat(cur)
                if stat.S_ISLNK(st.st_mode):
                    return False
                if st.st_uid not in (uid, 0) or (st.st_mode & 0o022) != 0:
                    return False
        st = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISREG(st.st_mode)
        and st.st_uid in (uid, 0)
        and (st.st_mode & 0o022) == 0
        and os.access(path, os.X_OK)
    )


def _find_ai_monitor_mcp(env: dict | None = None) -> str | None:
    """Locate maprisma-ai-monitor-mcp only in fixed trusted absolute locations (no PATH walk)."""
    raw_home = (env or {}).get("HOME") if isinstance(env, dict) else None
    home = raw_home if isinstance(raw_home, str) and raw_home.strip() else os.path.expanduser("~")
    user_candidate = os.path.join(
        home, ".local", "opt", "maprisma-ai-monitor", "bin", "maprisma-ai-monitor-mcp"
    )
    if _is_trusted_executable(user_candidate, check_user_prefix=home):
        return user_candidate
    sys_candidate = "/usr/bin/maprisma-ai-monitor-mcp"
    if _is_trusted_executable(sys_candidate):
        return sys_candidate
    return None


def _ai_journal_active(env: dict | None = None) -> bool:
    """Only forward usage if the user already has an AI Journal database or config file."""
    source_env = env if isinstance(env, dict) else os.environ
    raw_home = source_env.get("HOME")
    home = raw_home if isinstance(raw_home, str) and raw_home.strip() else os.path.expanduser("~")
    xdg_data = source_env.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
    xdg_config = source_env.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    for candidate in (
        os.path.join(xdg_data, "ai-monitor", "ai-monitor.sqlite3"),
        os.path.join(xdg_config, "ai-monitor", "config.json"),
    ):
        try:
            st = os.lstat(candidate)
            if stat.S_ISREG(st.st_mode):
                return True
        except OSError:
            continue
    return False


def forward_usage_to_ai_journal(
    *,
    agent: str,
    title: str,
    delta: dict,
    topic: str | None = None,
    summary: str | None = None,
    model: str | None = None,
    started_at: int | None = None,
    ended_at: int | None = None,
    outcome: str = "done",
    env: dict | None = None,
    binary: str | None = None,
) -> bool:
    """Best-effort forward ACP/structured token usage to Maprisma AI Journal."""
    if not isinstance(delta, dict):
        return False
    in_tok = _non_neg_int(delta.get("input_tokens")) + _non_neg_int(delta.get("cached_tokens"))
    out_tok = _non_neg_int(delta.get("output_tokens"))
    raw_cost = None if delta.get("has_cost") is False else _non_neg_float(delta.get("cost_usd"))
    if raw_cost is not None and raw_cost > 0.0:
        cost_usd = raw_cost
    elif delta.get("has_cost") is True and raw_cost == 0.0:
        cost_usd = 0.0
    else:
        cost_usd = None
    if in_tok == 0 and out_tok == 0 and (cost_usd is None or cost_usd <= 0.0):
        return False
    if binary is None and not _ai_journal_active(env):
        return False
    exe = binary or _find_ai_monitor_mcp(env)
    if not exe:
        return False
    payload = {
        "agent": str(agent or "Assistant")[:80],
        "title": str(title or "Agent task")[:160],
        "topic": (str(topic).strip()[:60] if topic else None),
        "summary": (str(summary).strip()[:500] if summary else None),
        "model": (str(model).strip()[:80] if model else None),
        "started_at": started_at,
        "ended_at": ended_at,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cost_usd": cost_usd,
        "outcome": outcome if outcome in ("done", "partial", "cancelled") else "done",
        "create_if_missing": True,
    }
    try:
        proc = subprocess.run(
            [exe, "--record-usage"],
            input=json.dumps(payload),
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
