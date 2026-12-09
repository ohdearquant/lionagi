# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`li stats` — read-only aggregate reporting over lionagi's StateDB."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from typing import Any

from lionhub.serve.cli.registration import CliDeclaration, auto_register

from .monitor import _since_timestamp

__all__ = (
    "GROUP_BY_COLUMNS",
    "add_stats_subparser",
    "run_stats",
)

# --group-by KEY -> sessions column. Closed vocabulary; see _query_run_stats.
GROUP_BY_COLUMNS: dict[str, str] = {
    "project": "project",
    "kind": "invocation_kind",
    "agent": "agent_name",
    "model": "model",
    "status": "status",
}

_DEFAULT_GROUP_BY = "project,kind"


def _validate_group_by(raw: str) -> list[str]:
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    valid = ", ".join(GROUP_BY_COLUMNS)
    if not keys:
        raise ValueError(f"--group-by must name at least one key. Valid keys: {valid}")
    invalid = [k for k in keys if k not in GROUP_BY_COLUMNS]
    if invalid:
        raise ValueError(f"Unknown --group-by key(s): {', '.join(invalid)}. Valid keys: {valid}")
    return keys


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


async def _query_run_stats(
    db: Any,
    *,
    since: float,
    group_by: list[str],
) -> list[dict[str, Any]]:
    """Aggregate sessions rows updated within the window, grouped by the requested keys.

    See docs/internals/cli.md for the group_by validate-before-interpolate contract.
    """
    select_cols = ", ".join(f"{GROUP_BY_COLUMNS[k]} AS {k}" for k in group_by)
    group_cols = ", ".join(GROUP_BY_COLUMNS[k] for k in group_by)
    query = (
        f"SELECT {select_cols}, "  # noqa: S608
        "COUNT(*) AS run_count, "
        "SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed, "
        "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed, "
        "MIN(started_at) AS first_at, "
        "MAX(started_at) AS last_at "
        "FROM sessions WHERE updated_at >= ? "
        f"GROUP BY {group_cols} "
        f"ORDER BY {group_cols}"
    )
    return await db.fetch_all(query, [since])


async def _run_stats_runs(*, since: float, group_by: list[str]) -> list[dict[str, Any]]:
    # readonly: a reporting command must never write to the DB it reports on,
    # even implicitly via schema-reconcile. See docs/internals/cli.md.
    from .machine import REASON_NOT_FOUND, readonly_state_db

    async with readonly_state_db() as (db, why):
        if db is None:
            if why["reason_code"] == REASON_NOT_FOUND:
                return []
            # The human surface has nowhere to put an availability wrapper, and
            # an empty table is the one thing it must not print here: it reads
            # as "no runs" for a store that was never opened.
            raise RuntimeError(f"the run store could not be read: {why['detail']}")
        return await _query_run_stats(db, since=since, group_by=group_by)


def _rows_for_json(rows: list[dict[str, Any]], group_by: list[str]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        out.append(
            {
                **{k: row.get(k) for k in group_by},
                "run_count": row["run_count"],
                "completed": row["completed"] or 0,
                "failed": row["failed"] or 0,
                "first_at": _iso(row["first_at"]),
                "last_at": _iso(row["last_at"]),
            }
        )
    return out


def _format_stats_table(rows: list[dict[str, Any]], group_by: list[str]) -> str:
    if not rows:
        return "(no runs in this window)"

    headers = [k.upper() for k in group_by] + [
        "RUN_COUNT",
        "COMPLETED",
        "FAILED",
        "FIRST_AT",
        "LAST_AT",
    ]
    data_rows: list[list[str]] = []
    for row in rows:
        values = [str(row.get(k)) if row.get(k) not in (None, "") else "(none)" for k in group_by]
        values.append(str(row["run_count"]))
        values.append(str(row["completed"] or 0))
        values.append(str(row["failed"] or 0))
        values.append(_iso(row["first_at"]) or "-")
        values.append(_iso(row["last_at"]) or "-")
        data_rows.append(values)

    widths = [max(len(headers[i]), *(len(r[i]) for r in data_rows)) for i in range(len(headers))]
    lines = ["  ".join(h.ljust(w) for h, w in zip(headers, widths, strict=True))]
    lines.append("  ".join("-" * w for w in widths))
    for r in data_rows:
        lines.append("  ".join(v.ljust(w) for v, w in zip(r, widths, strict=True)))
    return "\n".join(lines)


def _describe(wrapper: dict[str, Any], render: Any) -> str:
    """One figure's line: its value, or why there is none. Never a placeholder value."""
    if wrapper["available"]:
        return render(wrapper["value"])
    return f"unavailable ({wrapper['reason_code']}): {wrapper['detail']}"


def _format_host_load(load: dict[str, Any]) -> str:
    cpus = load["cpu_count"]
    platform = load["platform"] if cpus is None else f"{load['platform']} ({cpus} CPUs)"
    lines = [
        ("read at", load["read_at"]),
        ("platform", platform),
        (
            "load average",
            _describe(
                load["load_average"],
                lambda v: (
                    f"{v['one_minute']:.2f}  {v['five_minutes']:.2f}  "
                    f"{v['fifteen_minutes']:.2f}  (1, 5, 15 min)"
                ),
            ),
        ),
        (
            "memory pressure",
            _describe(load["memory_pressure"], lambda v: f"{v['level']} ({v['raw']})"),
        ),
    ]
    width = max(len(label) for label, _ in lines)
    return "\n".join(f"{label.ljust(width)}  {value}" for label, value in lines)


def _window_length(minutes: float) -> str:
    if minutes % 1440 == 0:
        return f"{minutes // 1440:g}-day window"
    if minutes % 60 == 0:
        return f"{minutes // 60:g}-hour window"
    return f"{minutes:g}-minute window"


def _age(seconds: float) -> str:
    if seconds < 0:
        return "observed in the future by this machine's clock"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds / size:.1f}{unit} ago"
    return f"{seconds:.0f}s ago"


def _format_usage_report(provider: str, report: dict[str, Any]) -> list[str]:
    lines = [f"  observed {report['observed_at'] or '(no time recorded)'}"]
    if provider == "codex":
        if report["plan_type"] is not None:
            lines.append(f"  plan {report['plan_type']}")
        if report["rate_limit_reached_type"] is not None:
            lines.append(f"  limit reached: {report['rate_limit_reached_type']}")
        for window in report["windows"]:
            lines.append(
                f"  {_window_length(window['window_minutes'])}: "
                f"{window['used_percent']:g}% used, resets {window['resets_at'] or 'at no stated time'}"
            )
    elif report["source"] == "usage_ledger":
        lines[0] += f" ({_age(report['age_seconds'])})"
        lines.append(f"  from the usage ledger, written by {report['writer']}")
        for window in report["windows"]:
            lines.append(
                f"  {window['name']}: {window['used_share'] * 100:g}% used, resets "
                f"{window['resets_at'] or 'at no stated time'}"
            )
    else:
        lines.append(f"  from run {report['run_id']}, status {report['status'] or 'not reported'}")
        for window in report["windows"]:
            used = window["utilization"]
            used_text = (
                "utilization not reported"
                if used is None
                else f"utilization {used:g} (scale {window['utilization_scale']})"
            )
            lines.append(
                f"  {window['name']}: {used_text}, resets "
                f"{window['resets_at'] or 'at no stated time'}, "
                f"status {window['status'] or 'not reported'}"
            )
    if not report["windows"]:
        lines.append("  no window reported")
    return lines


def _format_account_usage(view: dict[str, Any]) -> str:
    lines = [f"read at {view['read_at']}"]
    accounts = view["accounts"]
    if not accounts["available"]:
        lines.append(f"accounts {_describe(accounts, str)}")
        return "\n".join(lines)
    if not accounts["value"] and not view["unresolved"]:
        lines.append("(no subscription account is declared)")
    for row in accounts["value"]:
        lines.append("")
        lines.append(f"{row['name']} ({row['provider']})")
        usage = row["usage"]
        if usage["available"]:
            lines.extend(_format_usage_report(row["provider"], usage["value"]))
        else:
            lines.append(f"  {_describe(usage, str)}")
        if "ledger" in row:
            lines.append(f"  usage ledger {_describe(row['ledger'], str)}")
    if view["unresolved"]:
        lines.append("")
        lines.append(
            "declared but not resolved: "
            + ", ".join(f"{u['name']} ({u['provider']})" for u in view["unresolved"])
        )
    lines.append("")
    lines.append(
        f"Claude Code reports read from the newest {view['runs_scanned']} run(s) "
        f"(at most {view['run_scan_limit']})"
    )
    return "\n".join(lines)


def add_stats_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register `li stats` with argparse."""
    stats = subparsers.add_parser(
        "stats",
        help="Read-only aggregate reporting over lionagi's StateDB.",
        description="Aggregate views over state.db (the same substrate `li monitor` reads).",
    )
    stats_sub = stats.add_subparsers(dest="stats_command", required=True)

    runs = stats_sub.add_parser(
        "runs",
        help="Aggregate run counts by project/kind/agent/model/status.",
        description=(
            "Aggregate sessions rows updated within --since into run_count, "
            "completed, and failed counts per group. Read-only: no writes, "
            "no schema changes, no PRAGMA mutations."
        ),
    )
    runs.add_argument(
        "--since",
        default="7d",
        metavar="WINDOW",
        help="Only include runs updated within this window. Format: 30m, 1h, 7d. Default: 7d.",
    )
    runs.add_argument(
        "--group-by",
        default=_DEFAULT_GROUP_BY,
        metavar="KEY[,KEY...]",
        help=(
            "Comma-separated group keys from "
            f"{{{', '.join(GROUP_BY_COLUMNS)}}}. Default: {_DEFAULT_GROUP_BY}."
        ),
    )
    runs.add_argument(
        "--json",
        action="store_true",
        help="Emit a JSON array of row objects instead of an aligned table.",
    )

    host = stats_sub.add_parser(
        "host",
        help="Load average and memory pressure level of this machine.",
        description=(
            "Read the 1, 5 and 15 minute load averages and the kernel's memory "
            "pressure level (darwin only) of the machine this command runs on. "
            "Read-only: both come from the kernel in this process, and no other "
            "process is started."
        ),
    )
    host.add_argument(
        "--json",
        action="store_true",
        help="Emit one JSON object instead of aligned lines.",
    )

    accounts = stats_sub.add_parser(
        "accounts",
        help="Each subscription account's usage windows, as its provider last reported them.",
        description=(
            "For each declared subscription account, the usage windows its provider "
            "last reported: for Codex, the newest token_count record in the rollouts "
            "under the account's home; for Claude Code, the rate-limit report an agent "
            "run on the account recorded or, when a usage ledger directory is named, "
            "the account's file there, whichever was observed later (on a tie, the "
            "ledger's). Read-only: no "
            "provider is asked and no other process is started."
        ),
    )
    accounts.add_argument(
        "--json",
        action="store_true",
        help="Emit one JSON object instead of lines.",
    )
    accounts.add_argument(
        "--usage-ledger",
        default=None,
        metavar="DIR",
        help=(
            "The usage ledger directory: one <account>.json per Claude Code account, "
            "holding the newest usage report its writer saw. Default: the directory "
            "LIONAGI_USAGE_LEDGER_DIR names; with neither, no ledger is read."
        ),
    )


@auto_register(area="stats", cli=CliDeclaration(seed="stats", parser_factory=add_stats_subparser))
def run_stats(args: argparse.Namespace) -> int:
    """Dispatch `li stats` subcommand."""
    from lionagi.ln.concurrency import run_async
    from lionhub.orchestration.console import log_error

    if args.stats_command == "host":
        from ._host_load import host_load

        load = host_load()
        print(json.dumps(load) if args.json else _format_host_load(load))
        return 0

    if args.stats_command == "accounts":
        from ._account_usage import account_usage

        view = account_usage(usage_ledger=getattr(args, "usage_ledger", None))
        print(json.dumps(view) if args.json else _format_account_usage(view))
        # The declared accounts could not be read: there is no answer, only its reason.
        return 0 if view["accounts"]["available"] else 1

    if args.stats_command != "runs":
        return 1

    try:
        group_by = _validate_group_by(args.group_by)
    except ValueError as exc:
        log_error(str(exc))
        return 2

    try:
        since = _since_timestamp(args.since)
    except ValueError as exc:
        log_error(str(exc))
        return 2

    rows = run_async(_run_stats_runs(since=since, group_by=group_by))

    if args.json:
        print(json.dumps(_rows_for_json(rows, group_by)))
    else:
        print(_format_stats_table(rows, group_by))
    return 0


# ── machine result ────────────────────────────────────────────────────────────


def _machine_rows(rows: list[dict[str, Any]], group_by: list[str]) -> list[dict[str, Any]]:
    """One aggregate per group, timestamps left as the epoch seconds stored.

    The group keys stay nullable and stay null: a row whose project column is
    empty is a run that recorded no project, which is a different fact from a
    run in a project literally named "(none)", and the table's placeholder for
    it is a rendering choice that must not reach a machine caller.
    """
    return [
        {
            "group": {key: row.get(key) for key in group_by},
            "run_count": row["run_count"],
            "completed": row["completed"] or 0,
            "failed": row["failed"] or 0,
            "first_at": row["first_at"],
            "last_at": row["last_at"],
        }
        for row in rows
    ]


async def _machine_stats_runs_data(*, since_window: str, group_by: list[str]) -> dict[str, Any]:
    from .machine import available, readonly_state_db

    since = _since_timestamp(since_window)
    result: dict[str, Any] = {
        "group_by": group_by,
        "since": since_window,
        "since_epoch": since,
    }
    async with readonly_state_db() as (db, why):
        if db is None:
            result["groups"] = why
            return result
        rows = await _query_run_stats(db, since=since, group_by=group_by)
    result["groups"] = available(_machine_rows(rows, group_by))
    return result


def _machine_runs(argv: list[str]) -> dict[str, Any]:
    from lionagi.ln.concurrency import run_async

    from .machine import MachineError, machine_parser, parse_machine_argv

    parser = machine_parser("li stats runs")
    parser.add_argument("--since", default="7d", help=argparse.SUPPRESS)
    parser.add_argument(
        "--group-by", dest="group_by", default=_DEFAULT_GROUP_BY, help=argparse.SUPPRESS
    )
    args = parse_machine_argv(parser, argv)

    try:
        group_by = _validate_group_by(args.group_by)
        return run_async(_machine_stats_runs_data(since_window=args.since, group_by=group_by))
    except ValueError as exc:
        raise MachineError("invalid_input", str(exc)) from exc


def _machine_host(argv: list[str]) -> dict[str, Any]:
    from ._host_load import host_load
    from .machine import machine_parser, parse_machine_argv

    # No arguments: the parser exists so a stray one is refused, not ignored.
    parse_machine_argv(machine_parser("li stats host"), argv)
    return host_load()


def _machine_accounts(argv: list[str]) -> dict[str, Any]:
    from ._account_usage import account_usage
    from .machine import machine_parser, parse_machine_argv

    # No arguments: the parser exists so a stray one is refused, not ignored.
    parse_machine_argv(machine_parser("li stats accounts"), argv)
    return account_usage()


def machine_result(argv: list[str]) -> dict[str, Any]:
    """`li stats <sub> --machine`."""
    from .machine import machine_subcommand

    return machine_subcommand(
        "stats",
        argv,
        {"accounts": _machine_accounts, "host": _machine_host, "runs": _machine_runs},
        without_seam={},
    )
