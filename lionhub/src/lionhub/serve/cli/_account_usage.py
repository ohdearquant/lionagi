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
- Claude Code, from a usage ledger: when the operator names a ledger directory, the
  account's ``<account>.json`` there, written by whatever saw the provider's report.
  It covers sessions no lionagi run started. When the ledger and a run record both
  hold a report, the one observed later is shown, and its source is named.

Each account's figure travels in the availability wrapper of the machine-result
contract: no report found, a report that cannot be read and a report in a shape
this code does not know are three different answers, and none of them is zero use.
A row names the account and its provider, never where its credential or home is.
"""

from __future__ import annotations

import json
import os
import unicodedata
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

__all__ = (
    "CODEX_ROLLOUT_LIMIT",
    "CODEX_TAIL_BYTES",
    "RUN_SCAN_LIMIT",
    "USAGE_LEDGER_ENV",
    "UTILIZATION_SCALE_UNKNOWN",
    "account_usage",
    "claude_reports",
    "claude_usage",
    "codex_usage",
    "ledger_usage",
)

#: Newest rollout files read per Codex home, by modification time.
CODEX_ROLLOUT_LIMIT = 16
#: Bytes read from the end of each rollout; a record is one line.
CODEX_TAIL_BYTES = 1 << 20
#: Newest run directories read for Claude Code reports, by modification time.
RUN_SCAN_LIMIT = 500
#: What a Claude Code window says about the scale of its ``utilization``.
UTILIZATION_SCALE_UNKNOWN = "unknown"
#: The environment variable naming the usage ledger directory, when no option does.
USAGE_LEDGER_ENV = "LIONAGI_USAGE_LEDGER_DIR"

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
        handle.seek(start - 1 if start else 0)
        partial = start > 0 and handle.read(1) != b"\n"
        lines = handle.read(size - start).split(b"\n")
    if partial:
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


def _zoned_instant(value: Any) -> datetime | None:
    """An ISO 8601 time that names its zone; None for anything else."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


# A report dated further ahead of this clock than this is a wrong clock, not a newer
# report: read as newest, it would hide every later run record until real time caught up.
_LEDGER_CLOCK_SKEW = timedelta(minutes=5)

# A ledger file holds one small report; anything larger is not one, and is not read whole.
_LEDGER_MAX_BYTES = 1 << 20

# Control, format and line or paragraph separator characters: a terminal acts on them
# rather than showing them, so a name carrying one could rewrite the printed report.
_UNPRINTED_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def _is_label(value: Any) -> bool:
    """A non-empty string that prints as itself: no control or format characters."""
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not any(unicodedata.category(ch) in _UNPRINTED_CATEGORIES for ch in value)
    )


def _ledger_report(document: Any, now: datetime) -> tuple[dict[str, Any] | None, str | None]:
    """The report a ledger file holds, or what is wrong with it."""
    if not isinstance(document, dict):
        return None, "the file is not a JSON object"
    observed = _zoned_instant(document.get("observed_at"))
    if observed is None:
        return None, "observed_at is not an ISO 8601 time with a zone"
    if observed - now > _LEDGER_CLOCK_SKEW:
        return None, "observed_at is more than 5 minutes ahead of this clock"
    writer = document.get("writer")
    if not _is_label(writer):
        return None, "writer is not a non-empty string of printable characters"
    entries = document.get("windows")
    if not isinstance(entries, list):
        return None, "windows is not a list"
    windows = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            return None, f"window {index} is not a JSON object"
        name = entry.get("name")
        if not _is_label(name):
            return None, f"window {index}: name is not a non-empty string of printable characters"
        share = entry.get("used_share")
        # Compared, never converted: a JSON integer too large for a float stays an int
        # here, and NaN and the infinities fail the range.
        if not _is_number(share) or not 0 <= share <= 1:
            return None, f"window {name!r}: used_share is not a number from 0 to 1"
        resets = entry.get("resets_at")
        resets_at = None if resets is None else _zoned_instant(resets)
        if resets is not None and resets_at is None:
            return None, f"window {name!r}: resets_at is not an ISO 8601 time with a zone"
        windows.append(
            {
                "name": name,
                "used_share": share,
                "resets_at": None if resets_at is None else resets_at.astimezone(UTC).isoformat(),
            }
        )
    return {
        "source": "usage_ledger",
        "writer": writer,
        "observed_at": observed.astimezone(UTC).isoformat(),
        "age_seconds": round((now - observed).total_seconds(), 3),
        "windows": windows,
    }, None


def ledger_usage(
    directory: str | os.PathLike[str], name: str, *, now: datetime | None = None
) -> dict[str, Any]:
    """One account's report from the usage ledger *directory*, in the availability wrapper.

    The report is ``<name>.json`` in the directory. It must resolve inside the directory.
    A missing file, a file that cannot be read and a file in the wrong shape are three
    different answers, and none of them is zero use. A report whose ``observed_at`` is
    more than five minutes ahead of *now*, and a file larger than 1 MiB, are in the wrong
    shape.
    """
    from .machine import (
        REASON_MALFORMED,
        REASON_NOT_FOUND,
        REASON_UNREADABLE,
        available,
        unavailable,
    )

    # A detail never carries the path, so it names the error, not the exception's text.
    def why(exc: Exception) -> str:
        return getattr(exc, "strerror", None) or "it cannot be resolved"

    try:
        root = Path(directory).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        return unavailable(REASON_UNREADABLE, f"the usage ledger directory: {why(exc)}")
    try:
        path = (root / f"{name}.json").resolve(strict=True)
    except FileNotFoundError:
        return unavailable(REASON_NOT_FOUND, "the usage ledger has no file for this account")
    except (OSError, RuntimeError) as exc:
        # RuntimeError: a symbolic link loop, on the Python versions that raise it.
        return unavailable(REASON_UNREADABLE, f"the account's usage ledger file: {why(exc)}")
    if not path.is_relative_to(root):
        return unavailable(
            REASON_UNREADABLE,
            "the account's usage ledger file resolves outside the ledger directory",
        )
    try:
        with path.open("rb") as handle:
            raw = handle.read(_LEDGER_MAX_BYTES + 1)
    except OSError as exc:
        return unavailable(REASON_UNREADABLE, f"the account's usage ledger file: {why(exc)}")
    if len(raw) > _LEDGER_MAX_BYTES:
        return unavailable(REASON_MALFORMED, "the account's usage ledger file is larger than 1 MiB")
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return unavailable(REASON_MALFORMED, "the account's usage ledger file is not JSON")
    report, problem = _ledger_report(document, now or datetime.now(UTC))
    if report is None:
        return unavailable(REASON_MALFORMED, f"the account's usage ledger file: {problem}")
    return available(report)


def _newest_of(
    run_usage: dict[str, Any], ledger: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The figure an account row shows, and the ledger's answer when it must stay visible.

    With both available, the later ``observed_at`` wins, and a tie shows the ledger report,
    whose windows state their share of the limit.
    With one available, that one is shown, and a ledger file that could not be read or
    is in the wrong shape is returned beside it so the row still says so. With neither,
    a ledger or run-record problem is the row's reason ahead of a plain absence.
    """
    from .machine import REASON_MALFORMED, REASON_NOT_FOUND, REASON_UNREADABLE, unavailable

    problems = (REASON_UNREADABLE, REASON_MALFORMED)
    if run_usage["available"] and ledger["available"]:
        run_at = _zoned_instant(run_usage["value"]["observed_at"])
        ledger_at = _zoned_instant(ledger["value"]["observed_at"])
        if run_at is None or (ledger_at is not None and ledger_at >= run_at):
            return ledger, None
        return run_usage, None
    if ledger["available"]:
        return ledger, None
    beside = ledger if ledger["reason_code"] in problems else None
    if run_usage["available"]:
        return run_usage, beside
    if beside is not None:
        return ledger, None
    if run_usage["reason_code"] in problems:
        return run_usage, None
    return unavailable(REASON_NOT_FOUND, f"{run_usage['detail']}; {ledger['detail']}"), None


def account_usage(
    *,
    runs_root: Path | None = None,
    usage_ledger: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Every declared account with its provider's newest usage report.

    *usage_ledger* names the usage ledger directory; when it is None, the directory is
    the one ``LIONAGI_USAGE_LEDGER_DIR`` names, and with neither no ledger is read.
    """
    from lionhub.agent.subscription_accounts import SubscriptionAccountError, list_accounts

    from .machine import REASON_UNREADABLE, available, unavailable

    now = datetime.now(UTC)
    read_at = now.isoformat()
    if usage_ledger is not None and os.fspath(usage_ledger):
        ledger_dir, ledger_from = usage_ledger, "option"
    elif os.environ.get(USAGE_LEDGER_ENV):
        ledger_dir, ledger_from = os.environ[USAGE_LEDGER_ENV], "environment"
    else:
        ledger_dir, ledger_from = None, None
    try:
        accounts, unresolved = list_accounts()
    except SubscriptionAccountError as exc:
        return {
            "read_at": read_at,
            "accounts": unavailable(REASON_UNREADABLE, str(exc)),
            "unresolved": [],
            "runs_scanned": 0,
            "run_scan_limit": RUN_SCAN_LIMIT,
            "usage_ledger_from": ledger_from,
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
        row = {"name": account.name, "provider": account.provider, "usage": usage}
        if account.provider == "claude_code" and ledger_dir is not None:
            row["usage"], beside = _newest_of(
                usage, ledger_usage(ledger_dir, account.name, now=now)
            )
            if beside is not None:
                row["ledger"] = beside
        rows.append(row)
    return {
        "read_at": read_at,
        "accounts": available(rows),
        "unresolved": [{"provider": p, "name": n} for p, n in unresolved],
        "runs_scanned": runs_scanned,
        "run_scan_limit": RUN_SCAN_LIMIT,
        "usage_ledger_from": ledger_from,
    }
