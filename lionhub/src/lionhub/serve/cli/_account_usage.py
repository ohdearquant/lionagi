# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""What each subscription account's provider last said about its usage windows.

Neither provider is asked: nothing here calls a usage endpoint or starts a process.
Each account's figure is the newest report the provider already wrote down.

- Codex: the newest ``token_count`` record in the rollouts under the account's Codex
  home (``sessions/**/rollout-*.jsonl``), read when the view is asked for. Its
  windows are named by their length in minutes, as the record names them: which of
  ``primary`` and ``secondary`` is the shorter window is not fixed, and either may
  be null.
- Claude Code: the ``rate_limit_event`` its stream carried, which an agent run on the
  account records in its ``run.json`` as ``rate_limit``. The window names are the
  stream's own and form an open set. The scale of ``utilization`` has not been
  established (no non-zero sample has been read), so every window says so.

Each account's figure travels in the availability wrapper of the machine-result
contract: no report found, a report that cannot be read and a report in a shape
this code does not know are three different answers, and none of them is zero use.
A row names the account and its provider, never where its credential or home is.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = (
    "CODEX_ROLLOUT_LIMIT",
    "CODEX_TAIL_BYTES",
    "RUN_SCAN_LIMIT",
    "UTILIZATION_SCALE_UNKNOWN",
    "account_usage",
    "claude_reports",
    "claude_usage",
    "codex_usage",
)

#: Newest rollout files read per Codex home, by modification time.
CODEX_ROLLOUT_LIMIT = 16
#: Bytes read from the end of each rollout; a record is one line.
CODEX_TAIL_BYTES = 1 << 20
#: Newest run directories read for Claude Code reports, by modification time.
RUN_SCAN_LIMIT = 500
#: What a Claude Code window says about the scale of its ``utilization``.
UTILIZATION_SCALE_UNKNOWN = "unknown"

_CODEX_WINDOW_SLOTS = ("primary", "secondary")


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _instant(value: Any) -> str | None:
    """An epoch-seconds reset time as ISO 8601 UTC; None when it is not a number."""
    if not _is_number(value):
        return None
    try:
        return datetime.fromtimestamp(value, UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _codex_windows(rate_limits: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The record's windows, shortest first; None when one is not in the known shape."""
    windows = []
    for slot in _CODEX_WINDOW_SLOTS:
        entry = rate_limits.get(slot)
        if entry is None:
            continue
        if not isinstance(entry, dict):
            return None
        minutes, used = entry.get("window_minutes"), entry.get("used_percent")
        if not _is_number(minutes) or not _is_number(used):
            return None
        windows.append(
            {
                "window_minutes": minutes,
                "used_percent": used,
                "resets_at": _instant(entry.get("resets_at")),
            }
        )
    windows.sort(key=lambda window: window["window_minutes"])
    return windows


def _newest_token_count(path: Path) -> dict[str, Any] | None:
    """The last ``token_count`` record carrying rate limits in the tail of one rollout."""
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        start = max(0, size - CODEX_TAIL_BYTES)
        handle.seek(start)
        lines = handle.read().split(b"\n")
    if start > 0:
        # The read began inside a line.
        lines = lines[1:]
    for raw in reversed(lines):
        if b"token_count" not in raw:
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("type") != "event_msg":
            continue
        payload = record.get("payload")
        if (
            isinstance(payload, dict)
            and payload.get("type") == "token_count"
            and isinstance(payload.get("rate_limits"), dict)
        ):
            return record
    return None


def codex_usage(home: str | os.PathLike[str]) -> dict[str, Any]:
    """The newest usage windows Codex recorded under *home*, in the availability wrapper."""
    from .machine import (
        REASON_MALFORMED,
        REASON_NOT_FOUND,
        REASON_UNREADABLE,
        available,
        unavailable,
    )

    rollouts: list[tuple[float, Path]] = []
    try:
        for path in (Path(home) / "sessions").rglob("rollout-*.jsonl"):
            try:
                rollouts.append((path.stat().st_mtime, path))
            except FileNotFoundError:
                continue
    except OSError as exc:
        return unavailable(
            REASON_UNREADABLE, f"the account's Codex sessions: {exc.strerror or exc}"
        )
    if not rollouts:
        return unavailable(REASON_NOT_FOUND, "no Codex rollout under the account's home")
    rollouts.sort(key=lambda item: item[0], reverse=True)
    newest = rollouts[:CODEX_ROLLOUT_LIMIT]
    failure: OSError | None = None
    for _, path in newest:
        try:
            record = _newest_token_count(path)
        except OSError as exc:
            failure = exc
            continue
        if record is None:
            continue
        rate_limits = record["payload"]["rate_limits"]
        windows = _codex_windows(rate_limits)
        if windows is None:
            return unavailable(
                REASON_MALFORMED,
                "the newest token_count record has a rate-limit window without numeric "
                "window_minutes and used_percent",
            )
        return available(
            {
                "source": "codex_rollout",
                "observed_at": record.get("timestamp"),
                "plan_type": rate_limits.get("plan_type"),
                "limit_id": rate_limits.get("limit_id"),
                "rate_limit_reached_type": rate_limits.get("rate_limit_reached_type"),
                "windows": windows,
            }
        )
    if failure is not None:
        return unavailable(REASON_UNREADABLE, f"a Codex rollout: {failure.strerror or failure}")
    return unavailable(
        REASON_NOT_FOUND,
        f"no token_count record with rate limits in the newest {len(newest)} rollout(s)",
    )


def claude_reports(
    names: Iterable[str],
    *,
    runs_root: Path | None = None,
    limit: int = RUN_SCAN_LIMIT,
) -> tuple[dict[str, dict[str, Any]], int]:
    """The newest recorded Claude Code report per account in *names*, and how many runs were read.

    Reads the ``run.json`` of the newest *limit* run directories. A report is the
    ``rate_limit`` field of a run on a ``claude_code`` account; the newest is the one
    observed last. Each value carries the report and the ``run_id`` it came from. No runs
    directory reads as no runs.

    Raises:
        OSError: the runs directory is there and cannot be listed.
    """
    if runs_root is None:
        from lionagi import _paths

        runs_root = _paths.RUNS_ROOT
    wanted = set(names)
    if not wanted:
        return {}, 0
    try:
        candidates = []
        for path in runs_root.iterdir():
            try:
                if path.is_dir():
                    candidates.append((path.stat().st_mtime, path))
            except OSError:
                # Gone or unreadable since the listing: its record cannot be read either.
                continue
    except FileNotFoundError:
        return {}, 0
    candidates.sort(key=lambda item: item[0], reverse=True)
    scanned = candidates[:limit]
    newest: dict[str, dict[str, Any]] = {}
    for _, run_dir in scanned:
        try:
            manifest = json.loads((run_dir / "run.json").read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict) or manifest.get("account_provider") != "claude_code":
            continue
        name, report = manifest.get("account"), manifest.get("rate_limit")
        if name not in wanted or not isinstance(report, dict):
            continue
        observed = report.get("observed_at")
        if not isinstance(observed, str):
            continue
        held = newest.get(name)
        if held is None or observed > held["report"]["observed_at"]:
            newest[name] = {"run_id": run_dir.name, "report": report}
    return newest, len(scanned)


def _claude_windows(info: dict[str, Any]) -> list[dict[str, Any]] | None:
    unified = info.get("unifiedWindows")
    if unified is None:
        return []
    if not isinstance(unified, dict):
        return None
    windows = []
    for name in sorted(unified):
        entry = unified[name]
        if not isinstance(entry, dict):
            return None
        utilization = entry.get("utilization")
        if utilization is not None and not _is_number(utilization):
            return None
        status = entry.get("status")
        windows.append(
            {
                "name": name,
                "utilization": utilization,
                "utilization_scale": UTILIZATION_SCALE_UNKNOWN,
                "resets_at": _instant(entry.get("resetsAt")),
                "status": status if isinstance(status, str) else None,
            }
        )
    return windows


def claude_usage(found: dict[str, Any] | None, runs_scanned: int) -> dict[str, Any]:
    """One Claude Code account's figure from :func:`claude_reports`, in the availability wrapper."""
    from .machine import REASON_MALFORMED, REASON_NOT_FOUND, available, unavailable

    if found is None:
        return unavailable(
            REASON_NOT_FOUND,
            f"no run on this account recorded a rate-limit report in the newest "
            f"{runs_scanned} run(s)",
        )
    report = found["report"]
    info = report.get("info")
    windows = _claude_windows(info) if isinstance(info, dict) else None
    if windows is None:
        return unavailable(
            REASON_MALFORMED,
            f"run {found['run_id']} recorded a rate-limit report in a shape this view "
            "does not read",
        )

    def text(key: str) -> str | None:
        value = info.get(key)
        return value if isinstance(value, str) else None

    using_overage = info.get("isUsingOverage")
    return available(
        {
            "source": "run_record",
            "run_id": found["run_id"],
            "observed_at": report["observed_at"],
            "status": text("status"),
            "rate_limit_type": text("rateLimitType"),
            "resets_at": _instant(info.get("resetsAt")),
            "overage_status": text("overageStatus"),
            "is_using_overage": using_overage if isinstance(using_overage, bool) else None,
            "windows": windows,
        }
    )


def account_usage(*, runs_root: Path | None = None) -> dict[str, Any]:
    """Every declared account with its provider's newest usage report."""
    from lionhub.agent.subscription_accounts import SubscriptionAccountError, list_accounts

    from .machine import REASON_UNREADABLE, available, unavailable

    read_at = datetime.now(UTC).isoformat()
    try:
        accounts, unresolved = list_accounts()
    except SubscriptionAccountError as exc:
        return {
            "read_at": read_at,
            "accounts": unavailable(REASON_UNREADABLE, str(exc)),
            "unresolved": [],
            "runs_scanned": 0,
            "run_scan_limit": RUN_SCAN_LIMIT,
        }
    runs_failure: OSError | None = None
    try:
        reports, runs_scanned = claude_reports(
            (account.name for account in accounts if account.provider == "claude_code"),
            runs_root=runs_root,
        )
    except OSError as exc:
        reports, runs_scanned, runs_failure = {}, 0, exc
    rows = []
    for account in accounts:
        if account.provider == "codex":
            usage = codex_usage(account.location[0])
        elif runs_failure is not None:
            usage = unavailable(
                REASON_UNREADABLE,
                f"the run records: {runs_failure.strerror or runs_failure}",
            )
        else:
            usage = claude_usage(reports.get(account.name), runs_scanned)
        rows.append({"name": account.name, "provider": account.provider, "usage": usage})
    return {
        "read_at": read_at,
        "accounts": available(rows),
        "unresolved": [{"provider": p, "name": n} for p, n in unresolved],
        "runs_scanned": runs_scanned,
        "run_scan_limit": RUN_SCAN_LIMIT,
    }
