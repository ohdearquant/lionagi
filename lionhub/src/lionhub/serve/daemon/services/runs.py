from __future__ import annotations

import math
import os
import stat
import time
from pathlib import Path
from typing import Annotated, Any

from fastapi import HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from lionagi._errors import ValidationError
from lionagi.libs.path_safety import resolve_workspace_path
from lionhub.serve.daemon.routes import studio_route
from lionhub.serve.daemon.services._keyset_cursor import decode_cursor, encode_cursor
from lionhub.serve.daemon.services._path_safety import public_path
from lionhub.state.db import ACTIVE_SESSION_STATUSES, ACTIVE_STATUS_FILTER

from . import sessions as _sessions_svc
from .sessions import display_cost, display_model

# Read-only file viewer cap (ADR file-links feature): large artifacts are
# truncated rather than rejected outright, so a giant log still previews.
_MAX_FILE_READ_BYTES = 2_000_000

_STATUS_ALIASES: dict[str, set[str]] = {
    "done": {"done", "completed", "success", "finished"},
    "cancelled": {"cancelled", "canceled"},
    "canceled": {"cancelled", "canceled"},
    "aborted": {"aborted", "aborted_after_finish"},
    "timed_out": {"timed_out", "timeout"},
    "timeout": {"timed_out", "timeout"},
    "pending": {"pending", "prepared"},
    # Every run still in flight, selected before the page cap rather than
    # sieved out of a page of newer finished runs.
    ACTIVE_STATUS_FILTER: set(ACTIVE_SESSION_STATUSES),
}


class _RunListQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page: int = Field(default=1, ge=1, description="1-based page number")
    # Refuse oversized pages instead of letting one request monopolize the store.
    per_page: int = Field(
        default=20,
        ge=1,
        le=_sessions_svc.MAX_SESSION_PAGE,
        description=f"Rows per page (max {_sessions_svc.MAX_SESSION_PAGE})",
    )
    status: list[str] | None = Field(
        default=None,
        description=(
            "Repeated status filter. 'active' selects every run still in flight before the page "
            "limit applies."
        ),
    )
    # ADR-0079 replaced the old `worker` spelling; strict extras make a stale
    # caller fail visibly instead of returning an unfiltered list.
    playbook: str | None = Field(
        default=None, description="Case-insensitive playbook contains filter"
    )
    project: str | None = Field(default=None, description="Exact project name filter (ADR-0063)")
    project_null: bool = Field(default=False, description="Filter to runs with no project")
    tag: list[str] | None = Field(default=None, description="Repeated tag filter (AND-composed)")
    search: str | None = Field(
        default=None,
        description="Case-insensitive contains match on session name or agent name",
    )
    kind: list[str] | None = Field(
        default=None,
        description="Repeated orchestration-kind filter: agent, play, flow, fanout, show",
    )
    sort: str = Field(
        default="recent",
        description="Sort order: 'recent' (default) or 'cost' (highest reported spend first)",
    )
    cursor: str | None = Field(
        default=None,
        description=(
            "The next_cursor of the previous page of the 'active' list in its default order. "
            "That list is ordered by creation time, newest first, so a run updated while it is "
            "read keeps its place."
        ),
    )


def _run_cursor_filters(query: _RunListQuery) -> list[Any]:
    """The filters a run cursor is bound to; a page read under others refuses it."""
    return [
        query.playbook,
        query.project,
        query.project_null,
        sorted(set(query.tag)) if query.tag else None,
        query.search,
        sorted(set(query.kind)) if query.kind else None,
        ACTIVE_STATUS_FILTER,
    ]


def _normalize_status_filter(status: str | list[str] | None) -> set[str] | None:
    if status is None:
        return None
    if isinstance(status, str):
        status = [status]
    result: set[str] = set()
    for s in status:
        result |= _STATUS_ALIASES.get(s, {s})
    return result or None


# The orchestration-kind facet vocabulary a caller may filter by. "show"
# also admits "show-play" rows in SessionFilter; unknown values are refused
# at the route so a typo can't silently return an empty page.
VALID_KIND_FILTERS = frozenset({"agent", "play", "flow", "fanout", "show"})


def _normalize_kind_filter(kind: str | list[str] | None) -> set[str] | None:
    if kind is None:
        return None
    kinds = {kind} if isinstance(kind, str) else set(kind)
    invalid = kinds - VALID_KIND_FILTERS
    if invalid:
        raise HTTPException(
            status_code=422,
            detail=f"unknown kind filter: {sorted(invalid)}; valid: {sorted(VALID_KIND_FILTERS)}",
        )
    return kinds or None


def _detect_status(output: str, function: str) -> tuple[str, int | None]:
    if not output:
        return ("ok", None)
    lower = output.lower()
    exit_code: int | None = None
    for line in output.splitlines()[:8]:
        if "process exited with code" in line.lower():
            try:
                exit_code = int(line.rsplit(maxsplit=1)[-1].rstrip("."))
            except (ValueError, IndexError):
                pass
            break
        if line.lower().startswith("exit code:"):
            try:
                exit_code = int(line.split(":", 1)[1].strip())
            except (ValueError, IndexError):
                pass
            break
    if exit_code is not None and exit_code != 0:
        return ("error", exit_code)
    if any(kw in lower[:300] for kw in ("error:", "failed", "permission denied", "not found")):
        if "no such file or directory" in lower:
            return ("error", exit_code)
    return ("ok", exit_code)


def _session_liveness(s: dict[str, Any], ps_snapshot: str | None = None) -> bool | None:
    """Tri-state liveness for a running session row, via the shared admin oracle."""
    from lionhub.orchestration.scheduler.liveness import process_liveness

    ap = s.get("artifacts_path")
    return process_liveness(s, Path(ap) if ap else None, ps_snapshot)


def _run_row(s: dict[str, Any], now: float, *, process_alive: bool | None = None) -> dict[str, Any]:
    """Canonical Run row shape shared by list and detail routes.

    ``effective_health`` is a live-process diagnostic, not an execution
    outcome. Once the session is terminal there is no process health to
    report; callers must use ``status`` and its reason fields for the outcome.
    """
    effective_health: str | None = None
    if s.get("status") == "running":
        from lionhub.state.health import classify_session_health

        health = classify_session_health(
            s,
            now=now,
            process_alive=process_alive,
            has_artifacts=bool(s.get("artifacts_path")),
            has_stale_locks=False,
        )
        # The dashboard maps a live-but-quiet UNRESPONSIVE run onto "stuck".
        effective_health = health.value
    return {
        "id": s["id"],
        # ``id`` is the Session-projection identity accepted by every v1
        # Studio route. ``run_id`` is nullable CLI-run provenance and can be
        # shared by multiple Sessions; never fabricate one from ``id``.
        "session_id": s["id"],
        "run_id": s.get("run_id"),
        "name": s.get("name"),
        "playbook_name": s.get("playbook_name"),
        "agent_name": s.get("agent_name"),
        "invocation_kind": s.get("invocation_kind"),
        "show_topic": s.get("show_topic"),
        "show_play_name": s.get("show_play_name"),
        "source_kind": s.get("source_kind", "live"),
        "artifact_contract_json": s.get("artifact_contract_json"),
        "artifact_verification_json": s.get("artifact_verification_json"),
        "invocation_id": s.get("invocation_id"),
        "model": display_model(s.get("model")),
        "provider": s.get("provider"),
        "effort": s.get("effort"),
        "agent_hash": s.get("agent_hash"),
        "status": s.get("status", "completed"),
        "started_at": s.get("started_at"),
        "ended_at": s.get("ended_at"),
        "ended_at_is_approximate": bool(s.get("ended_at_is_approximate")),
        "created_at": s.get("created_at"),
        "updated_at": s.get("updated_at"),
        "last_message_at": s.get("last_message_at"),
        "effective_health": effective_health,
        "branch_count": s.get("branch_count", 0),
        "message_count": s.get("message_count", 0),
        "project": s.get("project"),
        "project_source": s.get("project_source"),
        "status_reason_code": s.get("status_reason_code"),
        "status_reason_summary": s.get("status_reason_summary"),
        # Cost-visibility contract: NULL means the run never reported a cost
        # (unknown), never coerced to 0.0 (free) — see usageFormat.ts.
        "total_cost_usd": display_cost(s.get("total_cost_usd"), s.get("provider")),
        "input_tokens": s.get("input_tokens"),
        "output_tokens": s.get("output_tokens"),
        "tags": [],
    }


async def list_runs(
    playbook: str | None = None,
    status: str | list[str] | None = None,
    project: str | None = None,
    project_null: bool = False,
    tag: list[str] | None = None,
    *,
    search: str | None = None,
    kind: str | list[str] | None = None,
    limit: int = _sessions_svc.MAX_SESSION_PAGE,
    offset: int = 0,
    sort: str = "recent",
    by_created: bool = False,
    before: tuple[float, str] | None = None,
) -> list[dict[str, Any]]:
    """One page of runs. Filters are applied in SQL so the page is selected
    rather than sieved out of a whole-store read; per-row liveness and tag
    hydration then touch only the rows actually being returned.

    ``by_created`` and ``before`` select the creation-ordered keyset page; see
    :func:`sessions.list_sessions`."""
    from lionhub.serve.daemon.services import run_tags_store as run_tags

    where = _sessions_svc.SessionFilter(
        playbook=playbook,
        statuses=_normalize_status_filter(status),
        project=project,
        project_null=project_null,
        tags=tag,
        search=search,
        kinds=_normalize_kind_filter(kind),
    )
    sessions = await _sessions_svc.list_sessions(
        limit=limit, offset=offset, where=where, sort=sort, by_created=by_created, before=before
    )
    now = time.time()
    out = []
    for s in sessions:
        alive: bool | None = None
        if s.get("status") == "running":
            from lionhub.orchestration.scheduler.liveness import (
                process_identity_is_foreign,
                resolve_process_liveness_probe,
            )

            # A foreign-host row is left unknown without paying for the scan — the scan reads
            # this machine's process table, so skipping it changes only the cost, not the verdict.
            if not process_identity_is_foreign(s):
                alive = await resolve_process_liveness_probe(
                    lambda snapshot, row=s: _session_liveness(row, snapshot)
                )
        out.append(_run_row(s, now, process_alive=alive))

    tagmap = await run_tags.tags_for_sessions([r["id"] for r in out])
    for r in out:
        r["tags"] = tagmap.get(r["id"], [])
    return out


def _status_ended_at_mismatch(run: dict[str, Any]) -> bool:
    """A row reporting ``status="running"`` alongside a non-null ``ended_at``
    is the write-path defect this guards against: two fields describing
    the same lifecycle event that disagree about it. Scoped to this one
    direction (not the reverse, a terminal row with a null ``ended_at``)
    because that population includes legitimate pre-existing rows -- rows
    written before the ``ended_at`` column, or imported from elsewhere --
    and flagging those would be a separate, undecided policy question."""
    return run.get("status") == "running" and run.get("ended_at") is not None


def paginate_runs(
    page_runs: list[dict[str, Any]],
    *,
    page: int,
    per_page: int,
    total: int,
) -> dict[str, Any]:
    """Wrap an already-selected page in the listing envelope. `total` is counted
    separately in SQL; it is never inferred from the length of the page, which
    would report a bounded answer as a complete one."""
    total_pages = math.ceil(total / per_page) if total else 0
    return {
        "runs": page_runs,
        "page": page,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
        "has_next": page < total_pages,
        "has_prev": page > 1,
        # Recomputed on every page fetch, not read from a stored flag, so a
        # future divergence between status and ended_at is visible without
        # anyone querying for it.
        "status_ended_at_mismatches": sum(1 for r in page_runs if _status_ended_at_mismatch(r)),
    }


async def get_run(
    run_id: str,
    *,
    message_limit: int = _sessions_svc.DEFAULT_MESSAGE_LIMIT,
    message_cursor: str | None = None,
) -> dict[str, Any] | None:
    """Run detail from StateDB; superset of the list Run row (via _run_row)
    plus detail-only fields. Fields absent from DB return None/""/{} to keep
    the frontend contract unchanged."""
    # The run row reads lifetime statistics (message_stats, last_message_at), so the
    # mode is named here rather than left to the service default.
    session = await _sessions_svc.get_session(
        run_id, message_limit=message_limit, message_cursor=message_cursor, stats="inline"
    )
    if session is None:
        return None

    artifacts_path = session.get("artifacts_path")
    artifact_root: Path | None = Path(artifacts_path) if artifacts_path else None

    branches: list[dict[str, Any]] = session.get("branches") or []
    step_count = len(branches)

    state_root: Path | None = artifact_root.parent if artifact_root else None

    # message_stats covers the full session progression, not the tail-windowed
    # page; fall back to windowed length only for legacy pre-message_stats payloads.
    message_stats = (
        session.get("message_stats") if isinstance(session.get("message_stats"), dict) else None
    )
    if message_stats is not None:
        message_count = message_stats.get("message_count", 0)
    else:
        message_count = sum(
            b.get("message_total") or len(b.get("messages") or [])
            for b in branches
            if isinstance(b, dict)
        )
    # DB-maintained full-session aggregate; prefer it over recomputing from
    # branches[].messages, which is only the display window.
    last_message_at = session.get("last_message_at")
    if last_message_at is None:
        last_message_at = max(
            (
                m.get("timestamp")
                for b in branches
                if isinstance(b, dict)
                for m in (b.get("messages") or [])
                if isinstance(m, dict) and m.get("timestamp") is not None
            ),
            default=None,
        )

    detail_session = {
        **session,
        "branch_count": len(branches),
        "message_count": message_count,
        "last_message_at": last_message_at,
    }
    if detail_session.get("status") == "running":
        from lionhub.orchestration.scheduler.liveness import resolve_process_liveness_probe

        alive = await resolve_process_liveness_probe(
            lambda snapshot: _session_liveness(detail_session, snapshot)
        )
    else:
        alive = None
    row = _run_row(detail_session, time.time(), process_alive=alive)

    from lionhub.serve.daemon.services import run_tags_store as run_tags

    tagmap = await run_tags.tags_for_sessions([run_id])
    row["tags"] = tagmap.get(run_id, [])

    return {
        **row,
        # Detail-only fields layered on top of the shared Run row.
        "state_root": public_path(state_root) if state_root else None,
        "artifact_root": public_path(artifact_root) if artifact_root else None,
        "worker_name": session.get("agent_name") or session.get("playbook_name") or "",
        "task": "",
        "step_count": step_count,
        "finished_at": session.get("ended_at"),
        "error": None,
        "cwd": None,
        "steps": _build_steps_from_db(branches),
        "graph": session.get("graph"),
        "manifest": {},
        "branches": branches,
        "message_limit": session.get("message_limit"),
        "message_cursor": session.get("message_cursor"),
        "message_next_cursor": session.get("message_next_cursor"),
        "message_stats": message_stats,
        # Failure-reason contract consumed by the run-detail panel's banner.
        "status_reason_code": session.get("status_reason_code"),
        "status_reason_summary": session.get("status_reason_summary"),
        "status_evidence_refs": session.get("status_evidence_refs"),
    }


def _build_steps_from_db(branches: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Build a steps list from DB-hydrated branch dicts. message_count/roles
    read from full-session message_stats (key-presence checked, not
    truthiness, so a legitimate 0 doesn't fall through to a fallback)."""
    if not branches:
        return None
    steps = []
    for b in branches:
        if not isinstance(b, dict):
            continue
        name = b.get("name") or b.get("agent_name") or "agent"
        messages = b.get("messages") or []
        branch_stats = b.get("message_stats") if isinstance(b.get("message_stats"), dict) else {}
        role_counts = dict(branch_stats.get("roles") or {})
        if "message_count" in branch_stats:
            message_count = branch_stats["message_count"]
        else:
            message_count = b.get("message_total") or len(messages)
        message_count = int(message_count)
        steps.append(
            {
                "step": name,
                "status": "completed" if message_count else "pending",
                "result": {
                    "agent": name,
                    "model": b.get("model") or "",
                    "message_count": message_count,
                    "roles": role_counts,
                },
                "messages": messages,
                "timestamp": b.get("started_at"),
            }
        )
    return steps if steps else None


@studio_route("/runs/", method="GET", area="runs", name="list_runs")
async def list_runs_route(
    query: Annotated[_RunListQuery, Query()],
) -> dict[str, Any]:
    page = query.page
    per_page = query.per_page
    status = query.status
    playbook = query.playbook
    project = query.project
    project_null = query.project_null
    tag = query.tag
    search = query.search
    kind = query.kind
    sort = query.sort
    if sort not in _sessions_svc._SESSION_SORTS:
        raise HTTPException(status_code=422, detail="sort must be one of: recent, cost")
    # The active list in its default order pages on (created_at, id), which never
    # changes: a run updated or finished during the read cannot push an unread run
    # past the cursor or onto a page already read.
    by_created = status == [ACTIVE_STATUS_FILTER] and sort == "recent"
    before: tuple[float, str] | None = None
    if query.cursor:
        if not by_created:
            raise ValidationError(
                "A cursor continues only the 'active' run list in its default order"
            )
        if page != 1:
            raise ValidationError("Send a cursor or a page, not both")
        before = decode_cursor(
            query.cursor, anchor="created_at", filters=_run_cursor_filters(query), what="run"
        )
    where = _sessions_svc.SessionFilter(
        playbook=playbook,
        statuses=_normalize_status_filter(status),
        project=project,
        project_null=project_null,
        tags=tag,
        search=search,
        kinds=_normalize_kind_filter(kind),
    )
    runs = await list_runs(
        playbook=playbook,
        status=status,
        project=project,
        project_null=project_null,
        tag=tag,
        search=search,
        kind=kind,
        limit=per_page,
        offset=(page - 1) * per_page,
        sort=sort,
        by_created=by_created,
        before=before,
    )
    total = await _sessions_svc.count_sessions(where)
    envelope = paginate_runs(runs, page=page, per_page=per_page, total=total)
    if by_created:
        # Whether the list goes on is read from the page, never from total: total
        # is counted in a separate read, so a run finishing in between can bring it
        # down to the page size while an unread run remains, and on a continued
        # page it still counts the runs already read. A full page continues.
        envelope["has_next"] = len(runs) == per_page
    # next_cursor continues the active list after this page's last run.
    envelope["next_cursor"] = (
        encode_cursor(
            anchor="created_at",
            position=runs[-1]["created_at"],
            row_id=runs[-1]["id"],
            filters=_run_cursor_filters(query),
        )
        if by_created and envelope["has_next"] and runs
        else None
    )
    # Tells a client this server understood the active filter: a server older
    # than it reads 'active' as a stored status and answers an empty page,
    # which must not be shown as "nothing running".
    envelope["active_only"] = ACTIVE_STATUS_FILTER in (status or [])
    return envelope


# Registered before /runs/{run_id} so the literal path is not captured as a run id.
@studio_route("/runs/projects", method="GET", area="runs", name="list_run_projects")
async def list_run_projects_route() -> dict[str, Any]:
    counts = await _sessions_svc.list_project_counts()
    counts.sort(key=lambda c: c.get("last_activity") or 0, reverse=True)
    total = sum(c["count"] for c in counts)
    return {"projects": counts, "total": total}


@studio_route("/runs/{run_id}", method="GET", area="runs", name="get_run")
async def get_run_route(
    run_id: str,
    message_limit: int = Query(default=_sessions_svc.DEFAULT_MESSAGE_LIMIT, ge=1, le=1000),
    message_cursor: str | None = Query(default=None),
) -> dict[str, Any]:
    # get_run reads from StateDB (same source as list_runs); no thread offload needed.
    try:
        run = await get_run(run_id, message_limit=message_limit, message_cursor=message_cursor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if run is None:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
    return run


def _open_regular_file_no_follow(root: Path, resolved: Path) -> int:
    """Open `resolved` (already containment-checked under `root`) through a
    root-anchored, no-follow descriptor walk (defends the TOCTOU window where
    a path component could be swapped for a symlink after validation).
    Caller owns closing the returned fd."""
    parts = resolved.relative_to(root).parts
    if not parts:
        raise PermissionError(f"no path components under root: {resolved!r}")
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for i, part in enumerate(parts):
            is_last = i == len(parts) - 1
            flags = os.O_RDONLY | os.O_NOFOLLOW
            if not is_last:
                flags |= os.O_DIRECTORY
            fd = os.open(part, flags, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = fd
        if not stat.S_ISREG(os.fstat(dir_fd).st_mode):
            raise PermissionError(f"not a regular file: {resolved!r}")
        return dir_fd
    except BaseException:
        os.close(dir_fd)
        raise


def _decode_capped_utf8(raw: bytes, cap: int) -> str | None:
    """Decode a byte-capped file read, tolerating only a multibyte UTF-8
    sequence that was split by the cap boundary itself.

    Returns the decoded text, or ``None`` if the slice is not valid UTF-8
    even once any boundary-truncated trailing sequence is set aside — i.e.
    the content is genuinely non-text/binary and should still 415,
    regardless of whether it happens to exceed the read cap.
    """
    raw_slice = raw[:cap]
    try:
        return raw_slice.decode("utf-8")
    except UnicodeDecodeError as exc:
        # Only tolerate an incomplete multibyte sequence cut off exactly at
        # the end of the slice (the cap boundary). Any other decode failure
        # -- an invalid start/continuation byte anywhere else in the slice --
        # means the content itself is not valid UTF-8.
        if exc.reason != "unexpected end of data" or exc.end != len(raw_slice):
            return None
        try:
            raw_slice[: exc.start].decode("utf-8")
        except UnicodeDecodeError:
            return None

        # Validate that the byte(s) immediately after the cap continue a valid
        # UTF-8 sequence, rejecting cases where the sequence is already invalid.
        try:
            if len(raw) > cap:
                raw[: cap + 1].decode("utf-8")
        except UnicodeDecodeError as exc_plus1:
            if exc_plus1.reason != "unexpected end of data":
                return None

        # Everything before the cut-off tail is confirmed valid UTF-8, so the
        # only thing being masked here is the boundary-truncated trailing
        # character itself -- safe to render it as a replacement character.
        return raw_slice.decode("utf-8", errors="replace")


async def get_run_file(run_id: str, path: str) -> dict[str, Any]:
    """Read-only content fetch for a file inside a run's artifact root;
    always re-validates against the live artifact root rather than trusting the caller."""
    session = await _sessions_svc.get_session(run_id, message_limit=1)
    if session is None:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
    artifacts_path = session.get("artifacts_path")
    if not artifacts_path:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' has no artifact root")
    artifact_root = Path(artifacts_path)
    if not artifact_root.exists():
        raise HTTPException(status_code=404, detail="Run artifact root no longer exists")
    root = artifact_root.resolve()

    try:
        resolved = resolve_workspace_path(path, root)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    try:
        fd = _open_regular_file_no_follow(root, resolved)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"File '{path}' not found") from exc
    except (OSError, PermissionError) as exc:
        raise HTTPException(status_code=403, detail=f"File '{path}' is not accessible") from exc

    try:
        size = os.fstat(fd).st_size
        # Read at most cap+1 bytes total; accumulate until EOF since os.read
        # may legally return short reads without signaling EOF.
        chunks: list[bytes] = []
        remaining = _MAX_FILE_READ_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(fd)

    truncated = len(raw) > _MAX_FILE_READ_BYTES
    if truncated:
        # A split multibyte UTF-8 sequence at the cap boundary must read as
        # truncation, not a binary file -- but a genuinely non-text file that
        # happens to exceed the cap must still 415, the same as a small one.
        content = _decode_capped_utf8(raw, _MAX_FILE_READ_BYTES)
        if content is None:
            raise HTTPException(status_code=415, detail="File is not text/UTF-8") from None
    else:
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(status_code=415, detail="File is not text/UTF-8") from None

    return {
        "path": str(resolved),
        "content": content,
        "size": size,
        "truncated": truncated,
    }


@studio_route("/runs/{run_id}/file", method="GET", area="runs", name="get_run_file")
async def get_run_file_route(run_id: str, path: str = Query(...)) -> dict[str, Any]:
    return await get_run_file(run_id, path)


# ADR-0076: /api/runs/{id}/events SSE (read stream/*.buffer.jsonl, forbidden
# by ADR-0055) and the rerun/delete stub routes were removed — run data is
# read-only per ADR-0076. Live monitoring: /api/sessions/{id}/stream;
# re-running: the terminal (`li play ...`). Restoring either requires an
# ADR-0076 amendment.
