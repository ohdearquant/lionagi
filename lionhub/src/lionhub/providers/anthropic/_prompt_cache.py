# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Where the cache marks of one Messages API request go (ADR-0127 Amendment 3).

The request is read as the API reads it: tools, then system blocks, then each message's content
blocks. Every block gets a prefix certificate: a running SHA-256 over the request through that
block, in three tiers (tools, system, messages), each seeded with the settings its cache depends
on and chained to the tier before it. Each message adds a boundary token carrying its role and
every message-level field except its content, so a block moved across a message boundary, or a
message inserted, changes every later certificate. The only edit before hashing is the removal of
``cache_control`` from the block itself. Equal certificates mean the requests are identical up to
that block; they say nothing about whether the provider still holds the entry.

A mark reaches an entry when it sits at or after the entry's block and at most 19 lookback
positions past it; a run of consecutive ``tool_use`` blocks, or of ``tool_result`` blocks, in one
message is one position.

Marks are chosen in this order, each while a slot of the four is free and the order of lifetimes
stays legal (no one-hour mark after a five-minute mark): a read of the deepest entry known to be
held on every route the request can take; the end of the turn, when more of the conversation
follows; one hour on the end of the tools and system blocks; a probe of each deeper entry whose
evidence is unknown, deepest first; the anchors the compiler names, when more follows. Marks the
caller placed are kept where they are and count toward the four.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from lionagi.service import _prompt_cache as ledger_mod

from .messages import _is_blank_text

if TYPE_CHECKING:
    from lionhub.providers.anthropic.accounts._router import RoutedCacheEvidence

__all__ = ("CERT_VERSION", "LOOKBACK", "MAX_MARKS", "Point", "place")

CERT_VERSION = "cert-v1"
LOOKBACK = 20
MAX_MARKS = 4
_UNMARKABLE = frozenset({"thinking", "redacted_thinking"})
_RUN_TYPES = frozenset({"tool_use", "tool_result"})
_SERVER_TOOL_PREFIXES = ("web_search", "web_fetch", "code_execution")
_FIVE = {"type": "ephemeral"}
_HOUR = {"type": "ephemeral", "ttl": "1h"}


@dataclass(slots=True)
class Point:
    """One block of the request: where it sits, what precedes it, and whether it takes a mark."""

    index: int
    position: int
    tier: str
    cert: str
    message: int | None
    slot: int
    markable: bool
    mark: str | None
    # Lifetimes of the caller's marks inside the block's own content, in the order sent.
    nested: tuple[str, ...] = ()


def _canon(value: Any) -> bytes:
    try:
        text = json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str
        )
    except TypeError:
        # Keys of mixed types cannot be sorted; such a block certifies in the order it has.
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return text.encode()


def _step(state: bytes, part: bytes) -> bytes:
    return hashlib.sha256(state + part).digest()


def _ttl(cache_control: Any) -> str:
    return "1h" if isinstance(cache_control, dict) and cache_control.get("ttl") == "1h" else "5m"


def _content_blocks(content: Any) -> list:
    if isinstance(content, str):
        # The API reads a string as one text block, so both forms certify alike.
        return [{"type": "text", "text": content}] if content.strip() else []
    return list(content) if isinstance(content, list) else []


def _caller_mark(block: Any) -> str | None:
    # Only a mark on the block itself takes a lookback position here. Marks inside a tool
    # result's own content count toward the four but are not credited with reaching an entry.
    if isinstance(block, dict) and block.get("cache_control") is not None:
        return _ttl(block["cache_control"])
    return None


def _nested_marks(block: Any) -> tuple[str, ...]:
    inner = block.get("content") if isinstance(block, dict) else None
    if not isinstance(inner, list):
        return ()
    return tuple(
        _ttl(b["cache_control"])
        for b in inner
        if isinstance(b, dict) and b.get("cache_control") is not None
    )


def points(payload: dict) -> tuple[list[Point], int]:
    """Every block of the request in the order the API reads it, and the marks already on it."""
    out: list[Point] = []
    caller = 0
    output_config = payload.get("output_config")
    state = _step(
        b"",
        _canon(
            {
                "cert": CERT_VERSION,
                "model": payload.get("model"),
                "thinking": payload.get("thinking"),
                "effort": output_config.get("effort") if isinstance(output_config, dict) else None,
            }
        ),
    )
    position = 0

    def add(block: Any, tier: str, message: int | None, slot: int, same_run: bool) -> None:
        nonlocal state, position, caller
        body = (
            {k: v for k, v in block.items() if k != "cache_control"}
            if isinstance(block, dict)
            else block
        )
        state = _step(state, _canon(body))
        if not same_run:
            position += 1
        markable = (
            isinstance(block, dict)
            and block.get("type") not in _UNMARKABLE
            and not _is_blank_text(block)
        )
        mark = _caller_mark(block)
        nested = _nested_marks(block)
        caller += (mark is not None) + len(nested)
        out.append(
            Point(len(out), position, tier, state.hex(), message, slot, markable, mark, nested)
        )

    for slot, tool in enumerate(payload.get("tools") or ()):
        add(tool, "tools", None, slot, False)
    state = _step(state, _canon({"speed": payload.get("speed")}))
    for slot, block in enumerate(payload.get("system") or ()):
        add(block, "system", None, slot, False)
    state = _step(state, _canon({"tool_choice": payload.get("tool_choice")}))
    for number, message in enumerate(payload.get("messages") or ()):
        if not isinstance(message, dict):
            state = _step(state, b"<msg>" + _canon(message))
            continue
        envelope = {k: v for k, v in message.items() if k != "content"}
        state = _step(state, b"<msg>" + _canon(envelope))
        previous = None
        for slot, block in enumerate(_content_blocks(message.get("content"))):
            kind = block.get("type") if isinstance(block, dict) else None
            add(block, "messages", number, slot, kind in _RUN_TYPES and kind == previous)
            previous = kind
    return out, caller


def _reaches(mark: Point, entry: Point) -> bool:
    return mark.index >= entry.index and mark.position - entry.position < LOOKBACK


class _Marks:
    """Caller and planner marks for one request, in the provider's block order."""

    def __init__(self, blocks: list[Point]) -> None:
        self.blocks = blocks
        self.ttls = {p.index: p.mark for p in blocks if p.mark is not None}
        self.roles = {i: ["caller"] for i in self.ttls}
        self.degraded: list[str] = []
        # Each content mark precedes the enclosing block's own mark.
        self.nested = {(p.index, k): ttl for p in blocks for k, ttl in enumerate(p.nested)}

    def has_slot(self) -> bool:
        return len(self.nested) + len(self.ttls) < MAX_MARKS

    def allows_ttl(self, index: int, ttl: str) -> bool:
        order = self.nested.copy()
        for i, lifetime in self.ttls.items():
            order[i, len(self.blocks[i].nested)] = lifetime
        order[index, len(self.blocks[index].nested)] = ttl
        seen_short = False
        for key in sorted(order):
            if order[key] == "5m":
                seen_short = True
            elif seen_short:
                return False
        return True

    def add(self, index: int, ttl: str, role: str) -> bool:
        if index in self.ttls:
            self.roles[index].append(role)
            return True
        if not self.has_slot():
            return False
        if not self.allows_ttl(index, ttl):
            self.degraded.append(f"ttl_order:{role}")
            return False
        self.ttls[index] = ttl
        self.roles[index] = [role]
        return True

    def reached(self, index: int) -> bool:
        return any(_reaches(self.blocks[i], self.blocks[index]) for i in self.ttls)

    def read(self, target: int, ttl: str, serving: list[tuple[Point, str]]) -> bool:
        """Return whether TTL order refused the read of an established entry."""
        if self.reached(target):
            return False
        for point, role in serving:
            if _reaches(point, self.blocks[target]):
                if self.add(point.index, "5m", role):
                    self.roles[point.index].append("read")
                    return False
                return self.has_slot()
        return not self.add(target, ttl, "read") and self.has_slot()

    def stable(self, index: int) -> None:
        if "caller" in self.roles.get(index, ()):
            if self.allows_ttl(index, "1h"):
                self.ttls[index] = "1h"
            elif self.ttls[index] == "5m":
                self.degraded.append("ttl_order:stable")
            self.roles[index].append("stable")
        else:
            self.add(index, "1h", "stable")


def _server_tools(payload: dict) -> bool:
    for tool in payload.get("tools") or ():
        kind = tool.get("type") if isinstance(tool, dict) else None
        if isinstance(kind, str) and kind.startswith(_SERVER_TOOL_PREFIXES):
            return True
    return False


def _has_hour_mark(value: Any) -> bool:
    """Whether ``value`` holds a cache mark of one hour at any depth."""
    if isinstance(value, dict):
        mark = value.get("cache_control")
        if isinstance(mark, dict) and mark.get("ttl") == "1h":
            return True
        return any(_has_hour_mark(inner) for inner in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_hour_mark(inner) for inner in value)
    return False


def _warm_evidence(parsed: Mapping[str, Any]) -> tuple[str | None, bool]:
    """The cache point a request is certified by, and whether a one-hour mark follows it.

    The point is the last block of the tools or the system that takes a mark and carries a
    one-hour one, and its certificate names the prefix up to and including that block. A request
    with no such block has no point and yields ``(None, False)``. The flag is true when a block
    read after the point carries a one-hour mark, at any depth, or when the request's own
    top-level one-hour mark has a block after the point to land on. A system or message content
    given as a string carries no mark.
    """
    blocks, _ = points(parsed)
    keys = [
        point
        for point in blocks
        if point.tier in ("tools", "system") and point.markable and point.mark == "1h"
    ]
    if not keys:
        return None, False
    key = keys[-1]
    tools = parsed.get("tools")
    system = parsed.get("system")
    later: list[Any] = []
    if key.tier == "tools":
        if isinstance(tools, list):
            later.extend(tools[key.slot + 1 :])
        if isinstance(system, list):
            later.extend(system)
    elif isinstance(system, list):
        later.extend(system[key.slot + 1 :])
    for message in parsed.get("messages") or ():
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            later.extend(content)
    if _has_hour_mark(later):
        return key.cert, True
    top = parsed.get("cache_control")
    if isinstance(top, dict) and top.get("ttl") == "1h":
        return key.cert, any(point.markable and point.index > key.index for point in blocks)
    return key.cert, False


def routed_cache_evidence(parsed: dict[str, Any]) -> RoutedCacheEvidence:
    """Describe cache and server-tool evidence from the body the router froze."""
    from lionhub.providers.anthropic.accounts._router import RoutedCacheEvidence

    cert, hour_after_key = _warm_evidence(parsed)
    return RoutedCacheEvidence(
        cert=cert,
        hour_after_key=hour_after_key,
        server_tools=_server_tools(parsed),
    )


def place(payload: dict, call: ledger_mod.PromptCacheCall | None) -> dict:
    """Mark ``payload`` in place and return the placement record.

    With no call context (a payload built outside a conversation request), the rows are empty and
    the request continues, which marks the end of the turn and one hour on the stable segment.
    """
    import time

    now = time.time()
    intent = call.intent if call is not None else "continuing"
    rows = call.ledger["entries"] if call is not None and call.ledger is not None else {}
    evicted_until = (call.ledger or {}).get("evicted_until") if call is not None else None
    anchors = call.anchors if call is not None else ()
    routes = ledger_mod.placement_routes()

    blocks, caller_count = points(payload)
    marks = _Marks(blocks)

    live = {
        p.index: rows[p.cert]
        for p in blocks
        if p.markable and p.cert in rows and ledger_mod.expires_at(rows[p.cert]) > now
    }
    established = [i for i, row in live.items() if ledger_mod.established(row, routes)]
    unknown = [i for i in live if i not in established]
    partly = [i for i in unknown if any(ledger_mod.established(live[i], {r}) for r in routes)]

    last_message = len(payload.get("messages") or ()) - 1
    tail = next(
        (
            p
            for p in reversed(blocks)
            if p.tier == "messages" and p.markable and p.message == last_message
        ),
        None,
    )
    stable = next((p for p in reversed(blocks) if p.tier != "messages" and p.markable), None)
    conversation = intent != "side"
    continuing = intent == "continuing"
    # A fold is expected before the next request, which then reads nothing written at the end
    # of this turn: no end-of-turn mark (ADR-0127 Amendment 4).
    tail_skip = call.tail_skip if call is not None and continuing else None
    turn_mark = continuing and tail is not None and tail_skip is None
    # Anchors the compiler names, as (message, block) places in the sent messages.
    anchor_points = []
    for anchor in anchors if continuing else ():
        for point in blocks:
            if (
                point.tier == "messages"
                and point.markable
                and (point.message, point.slot) == anchor
            ):
                anchor_points.append(point)
                break

    # 1. Read the deepest entry held on every route.
    target = max(established) if established and conversation else None
    order_refused = False
    if target is not None:
        serving = [(tail, "tail")] if turn_mark else []
        serving.extend((point, "anchor") for point in anchor_points)
        order_refused = marks.read(target, live[target].get("ttl") or "5m", serving)
    # 2. The end of the turn, when more of the conversation follows and no fold comes first.
    if turn_mark:
        marks.add(tail.index, "5m", "tail")
    # 3. One hour on the end of the tools and system blocks.
    if stable is not None:
        marks.stable(stable.index)
    # 4. Probe deeper entries whose evidence is unknown, deepest first.
    if conversation:
        floor = target if target is not None else -1
        for index in sorted((i for i in unknown if i > floor), reverse=True):
            if marks.reached(index):
                continue
            if (
                not marks.add(index, live[index].get("ttl") or "5m", "probe")
                and not marks.has_slot()
            ):
                marks.degraded.append("probe_slots")
                break
    # 5. The anchors, when more of the conversation follows. Each takes a mark of its own: a
    # later mark that reaches it reads an entry there but never writes or refreshes one.
    for point in anchor_points:
        marks.add(point.index, "5m", "anchor")

    # The guarantee is judged on the marks as they will be sent.
    g1: Any
    if target is None:
        g1 = {"excluded": "route_unselected" if partly else "no_established_candidate"}
    elif evicted_until and evicted_until > now:
        g1 = {"excluded": "ledger_evicted"}
    elif caller_count >= MAX_MARKS and not marks.reached(target):
        g1 = {"excluded": "caller_marks"}
    elif order_refused:
        g1 = {"excluded": "ttl_order"}
    elif live[target].get("length") is None:
        g1 = {"excluded": "length_unknown"}
    else:
        g1 = "met" if marks.reached(target) else "defect"

    _write(payload, blocks, marks.ttls, marks.roles)
    placed = [
        {
            "index": i,
            "position": blocks[i].position,
            "tier": blocks[i].tier,
            "cert": blocks[i].cert,
            "ttl": marks.ttls[i],
            "roles": marks.roles[i],
        }
        for i in sorted(marks.ttls)
    ]
    landing = [
        {
            "index": i,
            "cert": blocks[i].cert,
            "length": live[i].get("length"),
            "established_on": sorted(r for r in routes if ledger_mod.established(live[i], {r})),
        }
        for i in sorted(live)
        if marks.reached(i)
    ]
    record: dict[str, Any] = {
        "cert_version": CERT_VERSION,
        "intent": intent,
        "routes": sorted(routes),
        "blocks": len(blocks),
        "marks": placed,
        "landing": landing,
        "candidates": {"established": len(established), "unknown": len(unknown)},
        "g1": g1,
        "degraded": marks.degraded,
        "server_tools": _server_tools(payload),
    }
    if tail_skip is not None:
        record["tail_skip"] = dict(tail_skip)
    if target is not None:
        record["target"] = {
            "index": target,
            "cert": blocks[target].cert,
            "length": live[target].get("length"),
            "ttl": live[target].get("ttl"),
            "expires_at": ledger_mod.expires_at(live[target]),
        }
    return record


def _write(
    payload: dict, blocks: list[Point], ttls: dict[int, str], roles: dict[int, list[str]]
) -> None:
    """Write the chosen marks, copying each list and block it changes, never the caller's."""
    copied = set()
    for index, ttl in ttls.items():
        point = blocks[index]
        if roles[index] == ["caller"]:
            continue
        mark = dict(_HOUR if ttl == "1h" else _FIVE)
        if point.tier not in copied:
            payload[point.tier] = list(payload[point.tier])
            copied.add(point.tier)
        if point.tier != "messages":
            blocks_of_tier = payload[point.tier]
            blocks_of_tier[point.slot] = {**blocks_of_tier[point.slot], "cache_control": mark}
        else:
            message = payload["messages"][point.message]
            content = _content_blocks(message.get("content"))
            content[point.slot] = {**content[point.slot], "cache_control": mark}
            payload["messages"][point.message] = {**message, "content": content}
