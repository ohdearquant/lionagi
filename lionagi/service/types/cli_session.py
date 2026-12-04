# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from dataclasses import dataclass, field
from textwrap import shorten
from typing import Any


@dataclass
class CLISession:
    """Provider-agnostic accumulator for a CLI agent session (chunks, tool views, summary stats)."""

    session_id: str | None = None
    model: str | None = None

    # chronological log (StreamChunk instances)
    chunks: list = field(default_factory=list)

    # materialised views
    thinking_log: list[str] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)
    tool_uses: list[dict[str, Any]] = field(default_factory=list)
    tool_results: list[dict[str, Any]] = field(default_factory=list)

    # final summary
    result: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    model_usage: dict[str, Any] = field(default_factory=dict)
    total_cost_usd: float | None = None
    num_turns: int | None = None
    duration_ms: int | None = None
    duration_api_ms: int | None = None
    is_error: bool = False
    # the HTTP status a provider reported beside a terminal error, when it reported one
    error_status: Any = None
    # the provider's newest report on the account's usage windows, as it gave it, with
    # the time it was read: ``{"observed_at": <ISO 8601 UTC>, "info": {...}}``
    rate_limit: dict[str, Any] | None = None
    summary: dict | None = None
    activity: dict | None = None

    def populate_summary(self) -> None:
        self.summary = _extract_summary(self)

    def populate_activity(self) -> None:
        self.activity = _extract_activity(self)


# Tool-name families, named once because two extractors classify against
# them. Two copies of these lists could drift into disagreeing about whether
# a given tool counts as a file edit.
_READ_TOOLS = ("Read", "read", "read_file")
_WRITE_TOOLS = ("Write", "write", "write_file", "create_file")
_EDIT_TOOLS = ("Edit", "edit", "edit_file", "patch", "MultiEdit")


def _extract_activity(session: CLISession) -> dict[str, Any]:
    """Bounded, metadata-only record of what a leg did: tool call counts and
    file-operation counts, no raw tool inputs (those can hold file paths,
    shell commands and prompts — see populate_summary() for the full,
    opt-in detail) and no usage/cost (already summed downstream from
    response metadata). Bounded by distinct tool names, not call count, so a
    long run costs the same few keys as a short one.
    """
    tool_counts: dict[str, int] = {}
    file_operations = {"reads": 0, "writes": 0, "edits": 0}

    for tool_use in session.tool_uses:
        tool_name = tool_use.get("name", "unknown")
        tool_counts[tool_name] = tool_counts.get(tool_name, 0) + 1

        if tool_name in _READ_TOOLS:
            file_operations["reads"] += 1
        elif tool_name in _WRITE_TOOLS:
            file_operations["writes"] += 1
        elif tool_name in _EDIT_TOOLS:
            file_operations["edits"] += 1

    return {
        "tool_counts": tool_counts,
        "total_tool_calls": sum(tool_counts.values()),
        "file_operations": file_operations,
    }


def _extract_summary(session: CLISession) -> dict[str, Any]:
    tool_counts: dict[str, int] = {}
    tool_details: list[dict[str, Any]] = []
    file_operations: dict[str, list[str]] = {"reads": [], "writes": [], "edits": []}
    key_actions: list[str] = []

    for tool_use in session.tool_uses:
        tool_name = tool_use.get("name", "unknown")
        tool_input = tool_use.get("input", {})
        tool_id = tool_use.get("id", "")

        tool_counts[tool_name] = tool_counts.get(tool_name, 0) + 1
        tool_details.append({"tool": tool_name, "id": tool_id, "input": tool_input})

        if tool_name in _READ_TOOLS:
            file_path = tool_input.get("file_path", tool_input.get("path", "unknown"))
            file_operations["reads"].append(file_path)
            key_actions.append(f"Read {file_path}")

        elif tool_name in _WRITE_TOOLS:
            file_path = tool_input.get("file_path", tool_input.get("path", "unknown"))
            file_operations["writes"].append(file_path)
            key_actions.append(f"Wrote {file_path}")

        elif tool_name in _EDIT_TOOLS:
            file_path = tool_input.get("file_path", tool_input.get("path", "unknown"))
            file_operations["edits"].append(file_path)
            key_actions.append(f"Edited {file_path}")

        elif tool_name in ("Bash", "bash", "shell", "terminal", "run_shell_command"):
            command = tool_input.get("command", tool_input.get("cmd", ""))
            key_actions.append(f"Ran: {shorten(command, 53)}")

        elif tool_name in ("Glob", "glob"):
            key_actions.append(f"Searched files: {tool_input.get('pattern', '')}")

        elif tool_name in ("Grep", "grep"):
            key_actions.append(f"Searched content: {tool_input.get('pattern', '')}")

        elif tool_name in ("Task", "task", "Agent"):
            key_actions.append(f"Spawned agent: {tool_input.get('description', '')}")

        elif tool_name == "TodoWrite":
            key_actions.append(f"Created {len(tool_input.get('todos', []))} todos")

        elif tool_name.startswith("mcp__") or tool_name.startswith("mcp_"):
            key_actions.append(f"MCP {tool_name.replace('mcp__', '').replace('mcp_', '')}")

        else:
            key_actions.append(f"Used {tool_name}")

    key_actions = list(dict.fromkeys(key_actions)) if key_actions else ["No specific actions"]

    for op_type in file_operations:
        file_operations[op_type] = list(dict.fromkeys(file_operations[op_type]))

    result_summary = (session.result[:200] + "...") if len(session.result) > 200 else session.result

    return {
        "tool_counts": tool_counts,
        "tool_details": tool_details,
        "file_operations": file_operations,
        "key_actions": key_actions,
        "total_tool_calls": sum(tool_counts.values()),
        "result_summary": result_summary,
        "usage_stats": {
            "total_cost_usd": session.total_cost_usd,
            "num_turns": session.num_turns,
            "duration_ms": session.duration_ms,
            "duration_api_ms": session.duration_api_ms,
            **session.usage,
        },
    }
