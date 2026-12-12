# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Project an already sampled set of Studio summaries into the two attention lists."""

from collections.abc import Mapping, Sequence
from functools import cmp_to_key
from math import nan
from typing import Any, Literal

from typing_extensions import NotRequired, TypedDict

from lionhub.state.health import SessionHealth
from lionhub.state.reasons import SessionReasons
from lionhub.state.session_naming import agent_role_label

_Row = Mapping[str, Any]
_Reason = Literal["streak", "gated", "stuck", "failed", "stale", "unavailable"]


class AttentionItem(TypedDict):
    id: str
    kind: Literal["play", "schedule", "run", "invocation"]
    name: str
    reason: _Reason
    started_at: float | str | None
    href: str
    status: str | None
    streak_count: NotRequired[int]
    reason_summary: NotRequired[str]
    session_id: NotRequired[str | None]
    disposition: NotRequired[dict[str, Any]]


_ORDER = {"streak": 0, "gated": 1, "unavailable": 1, "stuck": 2, "failed": 3, "stale": 4}
_GATED = {"gated", "needs_review"}
_FAILED = {"failed", "error", "failure"}
# The board treats unrecognized run statuses as running, including legacy aliases.
_QUEUED_OR_FINISHED = {
    "queued",
    "pending",
    "planned",
    "received",
    "waiting",
    "scheduled",
    "completed",
    "done",
    "success",
    "finished",
    "running_complete",
    "director-managed-complete",
    "cancelled",
    "canceled",
    "aborted",
    "timed_out",
    "timeout",
}
_STALE_HEALTH = {SessionHealth.STALE, SessionHealth.ORPHANED, SessionHealth.ZOMBIE}
# ECMAScript trim() characters (the status chip and run label use browser whitespace).
_TRIM = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


def _recent_failure(row: _Row, now_sec: float) -> bool:
    ref = row.get("ended_at")
    if ref is None:
        ref = row.get("started_at")
    return ref is not None and now_sec - ref <= 24 * 60 * 60


def _run_reason(run: _Row, now_sec: float) -> _Reason | None:
    if (
        run.get("status_reason_summary") == "phantom_reaped"
        and run.get("status_reason_code") != SessionReasons.HEALTH_ZOMBIE_STALE_LOCKS
    ):
        return None
    status = (run.get("status") or "").lower()
    display_status = status.strip(_TRIM)
    if display_status in _FAILED:
        return "failed" if _recent_failure(run, now_sec) else None
    if status in _GATED:
        return "gated"
    health = run.get("effective_health")
    if health == SessionHealth.UNRESPONSIVE and display_status not in _QUEUED_OR_FINISHED:
        return "stuck"
    if health in _STALE_HEALTH:
        return "stale"
    return None


def _run_name(run: _Row) -> str:
    for key in ("name", "show_play_name", "playbook_name"):
        if value := (run.get(key) or "").strip(_TRIM):
            return value
    if agent := (run.get("agent_name") or "").strip(_TRIM):
        # Machine output is deterministic. Studio localizes this fallback from the same run.
        try:
            return agent_role_label(agent, run.get("started_at"))
        except (ValueError, OverflowError, OSError):
            return agent
    return run["id"][-12:]


def _sort_time(value: float | str | None) -> float:
    if not isinstance(value, str):
        return value or 0
    # Play metadata can contain an ISO string. JS subtraction treats it as NaN.
    text = value.strip(_TRIM)
    if not text:
        return 0
    if not text.isascii() or "_" in text:
        return nan
    try:
        if text.startswith(("0x", "0X", "0b", "0B", "0o", "0O")):
            return float(int(text, 0))
        if text.lstrip("+-").lower() in {"inf", "infinity"} and text not in {
            "Infinity",
            "+Infinity",
            "-Infinity",
        }:
            return nan
        return float(text)
    except ValueError:
        return nan
    except OverflowError:
        return float("inf")


def _compare_items(left: AttentionItem, right: AttentionItem) -> int:
    rank = _ORDER[left["reason"]] - _ORDER[right["reason"]]
    if rank:
        return rank
    delta = _sort_time(right["started_at"]) - _sort_time(left["started_at"])
    return (delta > 0) - (delta < 0)


def project_attention(
    *,
    runs: Sequence[_Row],
    invocations: Sequence[_Row],
    schedules: Sequence[_Row],
    dispositions: Mapping[str, _Row],
    gated_plays: Sequence[_Row],
    now_sec: float,
) -> tuple[list[AttentionItem], list[AttentionItem]]:
    """Return active and discharged rows. Source order breaks equal-reason, equal-time ties."""
    items: list[AttentionItem] = []
    for play in gated_plays:
        session_id = play.get("session_id")
        item: AttentionItem = {
            "id": play["id"],
            "kind": "play",
            "name": f"{play['topic']} / {play['play_name']}",
            "reason": "gated",
            "started_at": play.get("started_at"),
            "href": f"/fleet?s={session_id}" if session_id else "/fleet",
            "status": "gated" if play.get("status") is None else play["status"],
        }
        if play.get("live_state") == "unavailable":
            item["reason"] = "unavailable"
            item["status"] = None
        if "session_id" in play:
            item["session_id"] = session_id
        if play.get("feedback"):
            item["reason_summary"] = play["feedback"]
        items.append(item)

    for sched in schedules:
        count = sched.get("consecutive_failures") or 0
        if sched.get("enabled") and count >= 3:
            items.append(
                {
                    "id": f"sched:{sched['id']}",
                    "kind": "schedule",
                    "name": sched["name"],
                    "reason": "streak",
                    "started_at": sched.get("last_fired_at"),
                    "href": "/schedules",
                    "status": "failed"
                    if sched.get("last_status") is None
                    else sched["last_status"],
                    "streak_count": count,
                }
            )

    for run in runs:
        reason = _run_reason(run, now_sec)
        if reason is None:
            continue
        item = {
            "id": f"run:{run['id']}",
            "kind": "run",
            "name": _run_name(run),
            "reason": reason,
            "started_at": run.get("started_at"),
            "href": f"/runs/{run['id']}",
            "status": run.get("status"),
        }
        if reason == "failed" and run.get("status_reason_summary"):
            item["reason_summary"] = run["status_reason_summary"]
        items.append(item)

    for inv in invocations:
        status = (inv.get("status") or "").lower()
        if status in _GATED:
            reason = "gated"
        elif status in _FAILED and _recent_failure(inv, now_sec):
            reason = "failed"
        else:
            continue
        items.append(
            {
                "id": f"inv:{inv['id']}",
                "kind": "invocation",
                "name": inv["skill"],
                "reason": reason,
                "started_at": inv.get("started_at"),
                "href": f"/invocations/{inv['id']}",
                "status": inv["status"],
            }
        )

    items.sort(key=cmp_to_key(_compare_items))
    seen = set()
    active: list[AttentionItem] = []
    discharged: list[AttentionItem] = []
    for item in items:
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        disposition = dispositions.get(item["id"])
        # An acknowledgement recorded while a play was unreadable covers that state only.
        # Once the play reads as a gate again, the gate needs its own acknowledgement.
        if (
            disposition is not None
            and item["reason"] == "gated"
            and disposition.get("source_status") == "unavailable"
        ):
            disposition = None
        if disposition is not None:
            item["disposition"] = dict(disposition)
            state = disposition.get("state")
            discharge_states = (
                {"acknowledged"}
                if item["reason"] in {"gated", "unavailable"}
                else {"resolved", "expected", "snoozed"}
            )
            if state in discharge_states:
                discharged.append(item)
                continue
        active.append(item)
    return active, discharged
