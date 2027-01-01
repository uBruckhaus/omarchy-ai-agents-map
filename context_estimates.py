"""Read-only estimates from local metadata. No MCP requests or model calls."""
from dataclasses import dataclass

import mcp_tools
import skills_ctl


@dataclass(frozen=True)
class Estimate:
    names: tuple = ()
    tokens: int | None = None
    partial: bool = True
    instructions: int | None = None


def size(text):
    return len(text.encode("utf-8", "replace"))


def tools(server):
    data = mcp_tools.for_server(server)
    if not data or data.get("status") != "ok":
        return Estimate()
    total, names, partial = 0, [], False
    for tool in data["tools"]:
        names.append(tool["name"])
        params = tool.get("params")
        if not isinstance(params, list) or not all(isinstance(p, str) for p in params):
            partial = True
            params = []
        total += size(tool["name"]) + size(tool["description"]) + sum(map(size, params))
    return Estimate(tuple(names), (total + 3) // 4, partial or len(names) >= mcp_tools.MAX_TOOLS)


def skills(group):
    rows, partial = skills_ctl.member_metadata(group)
    if not rows:
        return Estimate()
    total = sum(size(name.split("/")[-1]) + size(desc) for name, desc, length in rows)
    return Estimate(tuple(name for name, desc, length in rows), (total + 3) // 4,
                    partial, sum(length for name, desc, length in rows))
