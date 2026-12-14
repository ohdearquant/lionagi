# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Studio daemon API contract gate.

Guards against CLI/daemon contract drift that was previously discovered
live rather than by CI: a URL-prefix bug where a misconfigured client base
URL doubled up the "/api" prefix (".../api/api/..."), and a CWD bug where a
spawned subprocess inherited the daemon's working directory instead of
resolving one explicitly, so behavior depended on how the daemon happened
to be launched.

Pins the daemon's actual, observed contract: (1) the full sorted
(method, path) route table, excluding FastAPI's auto-generated docs/schema
routes, as a golden list so adding/renaming/removing an endpoint forces a
deliberate edit here; (2) that `/api` appears exactly once in every mounted
route path; (3) per-endpoint success/404/422/400 response shape (status
code + sorted top-level JSON keys, not full payloads) for the admin,
session, and schedule endpoint families.

Everything is read empirically from the routers themselves
(lionhub/src/lionhub/serve/daemon/services/admin.py, sessions.py, schedules.py) and from
running the live app against a temp SQLite DB, following the existing
suite's `_patch_db` / `monkeypatch.setattr(..., DEFAULT_DB_PATH, ...)`
pattern -- never against ~/.lionagi.
"""

from __future__ import annotations

import re
import time
import uuid
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi", reason="studio extra not installed")
from fastapi.testclient import TestClient  # noqa: E402

import lionhub.state.db as state_db_mod
from lionhub.state.db import StateDB  # noqa: E402

from ._helpers import run_async  # noqa: E402

# 1. Golden route table -- excludes FastAPI's auto-generated docs/schema routes.

_DOCS_PATHS = frozenset({"/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"})

# Sorted (method, path) pairs for every non-docs route mounted on the live
# app, pinned 2026-07-30 against the actual route table (see
# lionhub/serve/daemon/routes.py::DAEMON_ROUTE_MODULES and
# apps/studio/backend/src/lionagi_studio/registry.py::_STUDIO_ROUTE_MODULES for the area modules that
# populate it, and app.py::_mount_studio_routes for the "/api" + route.path
# mounting rule).
_GOLDEN_ROUTES: tuple[tuple[str, str], ...] = (
    ("DELETE", "/api/agents/{name}"),
    ("DELETE", "/api/attention/dispositions/{item_id}"),
    ("DELETE", "/api/engine-defs/{def_id}"),
    ("DELETE", "/api/hooks/library/{name}"),
    ("DELETE", "/api/mcp/servers/{name}"),
    ("DELETE", "/api/operator/conversations/{conversation_id}"),
    ("DELETE", "/api/operator/conversations/{conversation_id}/attachments/{attachment_id}"),
    ("DELETE", "/api/playbooks/{name}"),
    ("DELETE", "/api/projects/{name}"),
    ("DELETE", "/api/schedules/{schedule_id}"),
    ("DELETE", "/api/sessions/{session_id}/tags/{tag:path}"),
    ("DELETE", "/api/workflow-defs/{def_id}"),
    ("GET", "/api/admin/doctor"),
    ("GET", "/api/admin/events"),
    ("GET", "/api/admin/health"),
    ("GET", "/api/admin/readiness"),
    ("GET", "/api/agents/"),
    ("GET", "/api/agents/{name}"),
    ("GET", "/api/approvals/evidence/verify"),
    ("GET", "/api/approvals/{approval_id}"),
    ("GET", "/api/artifacts/by-session/{session_id}"),
    ("GET", "/api/artifacts/{artifact_id}"),
    ("GET", "/api/attention/"),
    ("GET", "/api/attention/dispositions/"),
    ("GET", "/api/attention/dispositions/{item_id}/history"),
    ("GET", "/api/casts/"),
    ("GET", "/api/definitions/"),
    ("GET", "/api/definitions/{kind}/{name}"),
    ("GET", "/api/definitions/{kind}/{name}/versions/{version}"),
    ("GET", "/api/engine-catalog/blueprints"),
    ("GET", "/api/engine-catalog/preset"),
    ("GET", "/api/engine-catalog/presets"),
    ("GET", "/api/dispatch/"),
    ("GET", "/api/dispatch/{id}"),
    ("GET", "/api/engine-defs/"),
    ("GET", "/api/engine-defs/{def_id}"),
    ("GET", "/api/engine-runs/"),
    ("GET", "/api/engine-runs/{run_id}"),
    ("GET", "/api/hooks/library"),
    ("GET", "/api/identity"),
    ("GET", "/api/invocations/"),
    ("GET", "/api/invocations/{invocation_id}"),
    ("GET", "/api/launches/capabilities"),
    ("GET", "/api/launches/{invocation_id}/result"),
    ("GET", "/api/leg-blobs/{digest}"),
    ("GET", "/api/leg-blobs/{digest}/stat"),
    ("GET", "/api/mcp/servers/"),
    ("GET", "/api/mcp/servers/{name}"),
    ("GET", "/api/operator/conversations"),
    ("GET", "/api/operator/conversations/{conversation_id}"),
    ("GET", "/api/operator/conversations/{conversation_id}/attachments/{attachment_id}"),
    ("GET", "/api/operator/conversations/{conversation_id}/stream"),
    ("GET", "/api/operator/hooks"),
    ("GET", "/api/operator/models"),
    ("GET", "/api/playbook-templates/"),
    ("GET", "/api/playbook-templates/{name}"),
    ("GET", "/api/playbooks/"),
    ("GET", "/api/playbooks/{name}"),
    ("GET", "/api/plugins"),
    ("GET", "/api/plugins/{name}"),
    ("GET", "/api/plugins/{plugin_name}/agents/{agent_name}"),
    ("GET", "/api/plugins/{plugin_name}/skills/{skill_name}"),
    ("GET", "/api/projects/"),
    ("GET", "/api/projects/{name}"),
    ("GET", "/api/runs/"),
    ("GET", "/api/runs/projects"),
    ("GET", "/api/runs/{run_id}"),
    ("GET", "/api/runs/{run_id}/file"),
    ("GET", "/api/runs/{run_id}/resume"),
    ("GET", "/api/schedules/"),
    ("GET", "/api/schedules/limits"),
    ("GET", "/api/schedules/runs/{run_id}"),
    ("GET", "/api/schedules/{schedule_id}"),
    ("GET", "/api/schedules/{schedule_id}/runs"),
    ("GET", "/api/schedules/{schedule_id}/status"),
    ("GET", "/api/sessions/"),
    ("GET", "/api/sessions/{session_id}"),
    ("GET", "/api/sessions/{session_id}/signals"),
    ("GET", "/api/sessions/{session_id}/signals/page"),
    ("GET", "/api/sessions/{session_id}/stats"),
    ("GET", "/api/sessions/{session_id}/stream"),
    ("GET", "/api/shows/"),
    ("GET", "/api/shows/gated-plays"),
    ("GET", "/api/shows/{topic}"),
    ("GET", "/api/shows/{topic}/stream"),
    ("GET", "/api/skills/"),
    ("GET", "/api/skills/{name}"),
    ("POST", "/api/skills/{name}/validate"),
    ("GET", "/api/stats"),
    ("GET", "/api/stats/activity"),
    ("GET", "/api/stats/spend"),
    ("GET", "/api/stats/spend/rollup"),
    ("GET", "/api/teams/"),
    ("GET", "/api/teams/{team_id}"),
    ("GET", "/api/workflow-defs/"),
    ("GET", "/api/workflow-defs/{def_id}"),
    ("GET", "/health"),
    ("PATCH", "/api/operator/conversations/{conversation_id}"),
    ("PATCH", "/api/schedules/{schedule_id}"),
    ("POST", "/api/admin/maintenance"),
    ("POST", "/api/admin/prune"),
    ("POST", "/api/admin/prune-old-data"),
    ("POST", "/api/admin/transition"),
    ("POST", "/api/agents/{name}"),
    ("POST", "/api/agents/{name}/validate"),
    ("POST", "/api/approvals/"),
    ("POST", "/api/approvals/{approval_id}/consume"),
    ("POST", "/api/approvals/{approval_id}/deny"),
    ("POST", "/api/approvals/{approval_id}/grant"),
    ("POST", "/api/definitions/snapshot"),
    ("POST", "/api/definitions/{kind}/{name}"),
    ("POST", "/api/definitions/{kind}/{name}/rollback"),
    ("POST", "/api/engine-defs/"),
    ("POST", "/api/invocations/{invocation_id}/cancel"),
    ("POST", "/api/launches/"),
    ("POST", "/api/mcp/servers/"),
    ("POST", "/api/mcp/servers/{name}/check"),
    ("POST", "/api/mcp/servers/{name}/disable"),
    ("POST", "/api/mcp/servers/{name}/enable"),
    ("POST", "/api/mcp/servers/{name}/validate"),
    ("POST", "/api/operator/conversations"),
    ("POST", "/api/operator/conversations/{conversation_id}/attachments"),
    ("POST", "/api/operator/conversations/{conversation_id}/effects/{effect_id}/ack"),
    ("POST", "/api/operator/conversations/{conversation_id}/fork"),
    (
        "POST",
        "/api/operator/conversations/{conversation_id}/proposals/{proposal_id}/confirm",
    ),
    (
        "POST",
        "/api/operator/conversations/{conversation_id}/proposals/{proposal_id}/decision",
    ),
    (
        "POST",
        "/api/operator/conversations/{conversation_id}/requests/{request_id}/cancel",
    ),
    ("POST", "/api/operator/conversations/{conversation_id}/turns"),
    ("POST", "/api/operator/conversations/{conversation_id}/view"),
    ("POST", "/api/playbook-templates/{name}/install"),
    ("POST", "/api/playbooks/{name}"),
    ("POST", "/api/playbooks/{name}/run"),
    ("POST", "/api/playbooks/{name}/validate"),
    ("POST", "/api/projects/"),
    ("POST", "/api/projects/{name}/assign"),
    ("POST", "/api/runs/{run_id}/resume"),
    ("POST", "/api/schedules/"),
    ("POST", "/api/schedules/{schedule_id}/disable"),
    ("POST", "/api/schedules/{schedule_id}/enable"),
    ("POST", "/api/schedules/{schedule_id}/trigger"),
    ("POST", "/api/sessions/{session_id}/tags"),
    ("POST", "/api/shows/import"),
    ("POST", "/api/studio/disconnect"),
    ("POST", "/api/studio/pair"),
    ("POST", "/api/studio/pairing-codes"),
    ("POST", "/api/workflow-defs/"),
    ("POST", "/api/workflow-defs/{def_id}/check-run"),
    ("POST", "/api/workflow-defs/{def_id}/run"),
    ("PUT", "/api/agents/{name}"),
    ("PUT", "/api/attention/dispositions/{item_id}"),
    ("PUT", "/api/engine-defs/{def_id}"),
    ("PUT", "/api/hooks/library/{name}"),
    ("PUT", "/api/leg-blobs/{digest}"),
    ("PUT", "/api/mcp/servers/{name}"),
    ("PUT", "/api/operator/hooks"),
    ("PUT", "/api/playbooks/{name}"),
    ("PUT", "/api/projects/{name}"),
    ("PUT", "/api/sessions/{session_id}"),
    ("PUT", "/api/workflow-defs/{def_id}"),
)


_PARAM_NAME_RE = re.compile(r"\(\?P<\w+>")


def _normalize_route_match_shape(path_regex_pattern: str) -> str:
    """Erase parameter NAMES from a compiled Starlette path_regex pattern, keeping converter/regex semantics: the router dispatches on the compiled body, not the param spelling, so `{id}` and `{schedule_id}` shadow each other while a typed `{id:int}` (different regex body) stays a genuinely distinct shape."""
    return _PARAM_NAME_RE.sub("(?P<_>", path_regex_pattern)


def _entries_from_fastapi_app(app: fastapi.FastAPI) -> list[tuple[str, str, str]]:
    """(method, path, match_shape) for every route on a FastAPI app's route table, as a LIST -- a route registered twice at the same match shape produces two entries. HEAD is excluded (FastAPI auto-adds it for every GET, so it would double every GET row for no contract value)."""
    entries: list[tuple[str, str, str]] = []
    for route in app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if path is None or methods is None:
            # Non-endpoint route entries (e.g. a static asset Mount when a
            # frontend dist is configured) carry no HTTP method set at all.
            continue
        path_regex = getattr(route, "path_regex", None)
        match_shape = _normalize_route_match_shape(path_regex.pattern) if path_regex else path
        for method in methods:
            if method == "HEAD":
                continue
            entries.append((method, path, match_shape))
    return entries


def _find_duplicate_routes(
    entries: list[tuple[str, str, str]],
) -> dict[tuple[str, str], list[str]]:
    """Return {(method, match_shape): [path, path, ...]} for every match shape registered more than once -- keying on match_shape (not the raw path) catches routes that read as different source but compile to the same dispatch target, where FastAPI's router silently drops the later registration as dead code."""
    by_shape: dict[tuple[str, str], list[str]] = {}
    for method, path, match_shape in entries:
        by_shape.setdefault((method, match_shape), []).append(path)
    return {key: paths for key, paths in by_shape.items() if len(paths) > 1}


def _live_app_route_entries() -> list[tuple[str, str, str]]:
    """(method, path, match_shape) entries for every route on the live app,
    docs routes excluded. Preserves duplicates -- see _find_duplicate_routes."""
    from lionagi_studio.app import app

    return [
        (method, path, match_shape)
        for method, path, match_shape in _entries_from_fastapi_app(app)
        if path not in _DOCS_PATHS
    ]


def _live_app_routes() -> list[tuple[str, str]]:
    """(method, path) entries only, for callers that don't need match_shape."""
    return [(method, path) for method, path, _match_shape in _live_app_route_entries()]


def test_golden_route_table_matches_pinned_snapshot():
    """Any added/renamed/removed studio endpoint must be a deliberate edit here."""
    entries = _live_app_route_entries()

    duplicates = _find_duplicate_routes(entries)
    assert not duplicates, (
        "duplicate route registration(s) found -- distinct path spellings "
        "that FastAPI's router matches identically, each shadowing a "
        f"handler behind the first match: {duplicates}"
    )

    actual = sorted({(method, path) for method, path, _match_shape in entries})
    expected = sorted(_GOLDEN_ROUTES)
    missing = set(expected) - set(actual)
    unexpected = set(actual) - set(expected)
    assert not missing, f"routes removed/renamed since golden was pinned: {sorted(missing)}"
    assert not unexpected, f"routes added since golden was pinned: {sorted(unexpected)}"
    assert actual == expected


def test_golden_route_count_pinned():
    assert len(_GOLDEN_ROUTES) == 159


def _compiled_match_shape(path_template: str) -> str:
    """Real Starlette-compiled match shape for a path template, via an actual Route object (not a hand-typed regex) so the fixtures below can't drift from Starlette's own compile_path() output."""
    from starlette.routing import Route

    async def _noop() -> None:
        return None

    return _normalize_route_match_shape(Route(path_template, endpoint=_noop).path_regex.pattern)


def test_find_duplicate_routes_detects_a_shadowed_pair():
    shape_param = _compiled_match_shape("/api/schedules/{schedule_id}")
    shape_literal = _compiled_match_shape("/api/schedules/")
    assert shape_param != shape_literal

    entries = [
        ("GET", "/api/schedules/{schedule_id}", shape_param),
        ("GET", "/api/schedules/", shape_literal),
        ("GET", "/api/schedules/{schedule_id}", shape_param),
    ]
    assert _find_duplicate_routes(entries) == {
        ("GET", shape_param): ["/api/schedules/{schedule_id}", "/api/schedules/{schedule_id}"]
    }


def test_find_duplicate_routes_empty_for_unique_entries():
    shape = _compiled_match_shape("/api/schedules/")
    entries = [("GET", "/api/schedules/", shape), ("POST", "/api/schedules/", shape)]
    assert _find_duplicate_routes(entries) == {}


def test_normalize_route_match_shape_erases_param_names_but_keeps_converters():
    """Two untyped params with different names collapse to one shape; a
    typed converter stays distinct from the untyped param even when the
    name matches."""
    shape_schedule_id = _compiled_match_shape("/api/schedules/{schedule_id}")
    shape_id = _compiled_match_shape("/api/schedules/{id}")
    shape_id_int = _compiled_match_shape("/api/schedules/{id:int}")

    assert shape_schedule_id == shape_id
    assert shape_id_int != shape_id


def test_duplicate_route_registration_is_caught_on_a_live_fastapi_app():
    """End-to-end proof, not just a property of the tuple-list helper: since the studio_route registry's own dedup guard already raises on a same-shape duplicate, this mounts two identical-path routes directly on a throwaway FastAPI app to prove _live_app_routes() would still catch it if that guard were ever bypassed."""
    from fastapi import FastAPI

    app = FastAPI()

    async def _handler() -> dict:
        return {}

    app.add_api_route("/api/schedules/{schedule_id}", _handler, methods=["GET"])
    app.add_api_route(
        "/api/schedules/{schedule_id}", _handler, methods=["GET"]
    )  # shadows the first

    duplicates = _find_duplicate_routes(_entries_from_fastapi_app(app))
    assert len(duplicates) == 1
    (method, _match_shape), paths = next(iter(duplicates.items()))
    assert method == "GET"
    assert paths == ["/api/schedules/{schedule_id}", "/api/schedules/{schedule_id}"]


def test_duplicate_route_registration_with_different_param_names_is_caught():
    """/api/schedules/{schedule_id} and /api/schedules/{id} read as different
    source but compile to the same dispatch target, so the gate must name
    them as duplicates even though no two path strings are equal -- one
    route goes through an APIRouter + prefix (like real studio routers),
    proving match-shape normalization survives prefix compilation."""
    from fastapi import APIRouter, FastAPI

    app = FastAPI()

    async def _direct_handler() -> dict:
        return {}

    router = APIRouter(prefix="/api")

    @router.get("/schedules/{id}")
    async def _router_handler() -> dict:
        return {}

    app.include_router(router)
    app.add_api_route("/api/schedules/{schedule_id}", _direct_handler, methods=["GET"])

    duplicates = _find_duplicate_routes(_entries_from_fastapi_app(app))
    assert len(duplicates) == 1
    (method, _match_shape), paths = next(iter(duplicates.items()))
    assert method == "GET"
    assert sorted(paths) == ["/api/schedules/{id}", "/api/schedules/{schedule_id}"]


# 2. The /api prefix contract -- the double-prefix regression class.


def test_api_prefix_appears_exactly_once_in_every_route_path():
    """Guards the double-prefix regression class: a route-registration change that prepends '/api' a second time would produce '/api/api/...' paths, caught here by counting occurrences of the literal '/api' substring rather than just checking the leading prefix."""
    for _method, path in _live_app_routes():
        if path == "/health":
            assert "/api" not in path
            continue
        assert path.startswith("/api/"), f"non-/health route missing /api prefix: {path!r}"
        assert path.count("/api") == 1, f"route path repeats the /api prefix: {path!r}"


# Shared fixtures/helpers for the per-family response-shape pins below.


def _patch_db(monkeypatch, db_path: Path) -> None:
    """Point every service module's DB reference at a fresh temp path; must run before any seeding call since StateDB() re-reads DEFAULT_DB_PATH fresh per instantiation, and admin.py/sessions.py additionally cache the path in their own module-level `_DB`."""

    # An environment with LIONAGI_STUDIO_AUTH_TOKEN set (a dev machine, CI)
    # would make every unauthenticated request in this file 401 before it
    # ever reaches the handler being pinned -- neutralize it, matching the
    # delenv pattern the rest of this suite uses (test_security_batch1.py,
    # test_audit_remediation.py, test_launches_api.py, test_startup_warnings.py).
    monkeypatch.delenv("LIONAGI_STUDIO_AUTH_TOKEN", raising=False)

    # StateDB's path cascade consults settings.LIONAGI_STATE_DB_URL BEFORE
    # DEFAULT_DB_PATH, so an environment with that set (dev machine, CI)
    # would route these tests at the real configured DB — neutralize it.
    # AppSettings is frozen, so swap the module's reference for a copy.
    monkeypatch.setattr(
        state_db_mod,
        "settings",
        state_db_mod.settings.model_copy(update={"LIONAGI_STATE_DB_URL": None}),
    )
    monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", db_path)
    # db_maintenance imports DEFAULT_DB_PATH by value, so the state_db_mod
    # patch above never reaches its own module-level binding.
    monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", db_path)


def _make_client() -> TestClient:
    from lionagi_studio.app import app

    return TestClient(
        app,
        base_url="http://127.0.0.1:8765",
        headers={"Content-Type": "application/json"},
    )


async def _seed_completed_session(db_path: Path, session_id: str) -> None:
    prog_id = f"{session_id}-prog"
    async with StateDB(db_path) as db:
        await db.create_progression(prog_id)
        await db.create_session(
            {
                "id": session_id,
                "progression_id": prog_id,
                "name": "gate-test-session",
                "status": "completed",
                "started_at": time.time() - 10,
                "ended_at": time.time(),
            }
        )


async def _seed_running_session(db_path: Path, session_id: str) -> None:
    prog_id = f"{session_id}-prog"
    async with StateDB(db_path) as db:
        await db.create_progression(prog_id)
        await db.create_session(
            {
                "id": session_id,
                "progression_id": prog_id,
                "name": "gate-test-running-session",
                "status": "running",
                "started_at": time.time(),
            }
        )


# 3a. Admin endpoint family.


def test_admin_doctor_response_shape(tmp_path, monkeypatch):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.get("/api/admin/doctor")
    assert r.status_code == 200
    assert sorted(r.json().keys()) == ["db_health", "diagnostic_run_at", "phantom_sessions"]


def test_admin_health_response_shape(tmp_path, monkeypatch):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.get("/api/admin/health")
    assert r.status_code == 200
    assert sorted(r.json().keys()) == [
        "code_identity",
        "db",
        "diagnostic_run_at",
        "process_snapshot",
        "scheduler_timezone",
        "sessions",
    ]


def test_admin_events_response_shape(tmp_path, monkeypatch):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.get("/api/admin/events")
    assert r.status_code == 200
    assert sorted(r.json().keys()) == ["events"]


def test_admin_transition_success_response_shape(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    sid = str(uuid.uuid4())
    run_async(_seed_running_session(db_path, sid))
    client = _make_client()

    r = client.post(
        "/api/admin/transition",
        json={"session_ids": [sid], "target_status": "failed", "reason": "gate pin"},
    )
    assert r.status_code == 200
    assert sorted(r.json().keys()) == ["event_id", "skipped", "transitioned"]


def test_admin_transition_missing_reason_400_shape(tmp_path, monkeypatch):
    """Body validates fine (session_ids + target_status present) but the
    handler's own reason_code-required check fails -- a 400, not 422."""
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.post(
        "/api/admin/transition",
        json={"session_ids": ["x"], "target_status": "failed"},
    )
    assert r.status_code == 400
    assert sorted(r.json().keys()) == ["detail"]


def test_admin_transition_malformed_body_422_shape(tmp_path, monkeypatch):
    """Missing required fields (session_ids, target_status) fails pydantic
    validation before the handler ever runs."""
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.post("/api/admin/transition", json={})
    assert r.status_code == 422
    assert sorted(r.json().keys()) == ["detail"]


def test_admin_maintenance_checkpoint_response_shape(tmp_path, monkeypatch):
    """No DB on disk yet -- checkpoint_state_db's no-op shape."""
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.post("/api/admin/maintenance", json={"action": "checkpoint"})
    assert r.status_code == 200
    assert sorted(r.json().keys()) == [
        "action",
        "busy",
        "checkpointed",
        "elapsed_ms",
        "log_pages",
        "mode",
        "wal_bytes_before",
    ]


def test_admin_maintenance_malformed_action_422_shape(tmp_path, monkeypatch):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.post("/api/admin/maintenance", json={"action": "not-a-real-action"})
    assert r.status_code == 422
    assert sorted(r.json().keys()) == ["detail"]


def test_admin_prune_old_data_response_shape(tmp_path, monkeypatch):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.post("/api/admin/prune-old-data", json={})
    assert r.status_code == 200
    assert sorted(r.json().keys()) == ["dispatch_purged", "runs_pruned", "sessions_pruned"]


# 3b. Sessions endpoint family.

_SESSION_DETAIL_KEYS = sorted(
    [
        "agent_hash",
        "agent_name",
        "artifact_contract_json",
        "artifact_verification_json",
        "artifacts_path",
        "branches",
        "created_at",
        "duration_ms",
        "effort",
        "ended_at",
        "ended_at_is_approximate",
        "graph",
        "has_control_consumer",
        "id",
        "input_tokens",
        "invocation_id",
        "invocation_kind",
        "last_message_at",
        "message_cursor",
        "message_limit",
        "message_next_cursor",
        "message_stats",
        "model",
        "name",
        "node_metadata",
        "output_tokens",
        "pause_is_held",
        "playbook_name",
        "run_id",
        "project",
        "project_source",
        "provider",
        "segments",
        "show_play_name",
        "show_topic",
        "source_kind",
        "source_show",
        "started_at",
        "status",
        "status_evidence_refs",
        "status_reason_code",
        "status_reason_summary",
        "total_cost_usd",
        "updated_at",
        "user_label",
    ]
)


def test_sessions_list_response_shape(tmp_path, monkeypatch):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.get("/api/sessions/")
    assert r.status_code == 200
    # The listing is bounded, so it also reports what it left out.
    assert sorted(r.json().keys()) == [
        "limit",
        "offset",
        "sessions",
        "total",
        "truncated",
    ]


def test_sessions_detail_response_shape(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    sid = str(uuid.uuid4())
    run_async(_seed_completed_session(db_path, sid))
    client = _make_client()

    r = client.get(f"/api/sessions/{sid}")
    assert r.status_code == 200
    assert sorted(r.json().keys()) == _SESSION_DETAIL_KEYS


def test_sessions_detail_404_shape(tmp_path, monkeypatch):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.get(f"/api/sessions/{uuid.uuid4()}")
    assert r.status_code == 404
    assert sorted(r.json().keys()) == ["detail"]


def test_sessions_detail_malformed_cursor_400_shape(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    sid = str(uuid.uuid4())
    run_async(_seed_completed_session(db_path, sid))
    client = _make_client()

    r = client.get(f"/api/sessions/{sid}", params={"message_cursor": "not-valid-base64-json!!"})
    assert r.status_code == 400
    assert sorted(r.json().keys()) == ["detail"]


# 3c. Schedules endpoint family.

# The projected detail shape. The schedules table carries roughly twice this many
# columns; the route serves this allow-list, so a column added later stays private
# until it is named both here and in the service's own list.
_SCHEDULE_DETAIL_KEYS = sorted(
    [
        "action_agent",
        # Read back by `li schedule create --machine` to report the execution root
        # that was actually persisted. Record route only; no list surface serves it.
        "action_cwd",
        "action_kind",
        "action_model",
        "action_playbook",
        "action_project",
        "action_prompt",
        "budget_tokens",
        "budget_usd",
        "consecutive_failures",
        "created_at",
        "cron_expr",
        # The project and member name a declared row was resolved from; null on a
        # row created over HTTP, as this one is.
        "declared_name",
        "declared_project",
        "description",
        "enabled",
        "github_filter",
        "github_repo",
        "health_last_outcome",
        "health_last_outcome_at",
        "health_since",
        "health_state",
        "id",
        "interval_sec",
        "last_evaluated_at",
        "last_fired_at",
        # The poller's own liveness gauges: stamped on every healthy poll
        # including an empty one, so they are what separates a github_poll
        # schedule still reading a quiet repo from one that stopped.
        "last_healthy_poll_at",
        "last_status",
        # The latest definition change and whether its history is readable.
        # Record route only; no list surface serves it.
        "lifecycle",
        "max_runs",
        "missed_fire_policy",
        "name",
        "next_fire_at",
        "on_fail",
        "on_success",
        "overlap_policy",
        "poll_interval_sec",
        "poller_consecutive_401",
        "project",
        "recent_runs",
        "trigger_type",
        "updated_at",
    ]
)


def _create_gate_schedule(db_path: Path) -> str:
    async def _create() -> str:
        import lionhub.serve.daemon.services.schedules as schedules_mod

        created = await schedules_mod.create_schedule(
            {
                "name": f"gate-test-{uuid.uuid4().hex[:8]}",
                "trigger_type": "cron",
                "cron_expr": "0 18 * * *",
                "action_kind": "agent",
                "action_prompt": "ping",
            }
        )
        return created["id"]

    return run_async(_create())


def test_schedules_list_response_shape(tmp_path, monkeypatch):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.get("/api/schedules/")
    assert r.status_code == 200
    assert sorted(r.json().keys()) == ["limit", "offset", "schedules", "total", "truncated"]


def test_schedules_limits_response_shape(tmp_path, monkeypatch):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.get("/api/schedules/limits")
    assert r.status_code == 200
    assert sorted(r.json().keys()) == [
        "current_adhoc_inflight",
        "current_holders",
        "current_inflight",
        "max_adhoc_concurrent",
        "max_scheduled_concurrent",
    ]


def test_schedules_create_response_shape(tmp_path, monkeypatch):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.post(
        "/api/schedules/",
        json={
            "name": f"gate-create-{uuid.uuid4().hex[:8]}",
            "trigger_type": "cron",
            "cron_expr": "0 18 * * *",
            "action_kind": "agent",
            "action_prompt": "ping",
        },
    )
    assert r.status_code == 201
    assert sorted(r.json().keys()) == ["created_at", "id", "name"]


def test_schedules_create_malformed_body_422_shape(tmp_path, monkeypatch):
    """action_kind is a required pydantic field; omitting it never reaches the handler."""
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.post(
        "/api/schedules/",
        json={"name": "missing-action-kind", "trigger_type": "cron"},
    )
    assert r.status_code == 422
    assert sorted(r.json().keys()) == ["detail"]


def test_schedules_create_domain_validation_400_shape(tmp_path, monkeypatch):
    """Body is pydantic-valid but violates a domain rule (cron trigger with
    no cron_expr) -- create_schedule() raises ValueError, mapped to 400."""
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.post(
        "/api/schedules/",
        json={"name": "no-cron-expr", "trigger_type": "cron", "action_kind": "agent"},
    )
    assert r.status_code == 400
    assert sorted(r.json().keys()) == ["detail"]


def test_schedules_detail_response_shape(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    r = client.get(f"/api/schedules/{schedule_id}")
    assert r.status_code == 200
    assert sorted(r.json().keys()) == _SCHEDULE_DETAIL_KEYS


def test_schedules_detail_response_shape_with_budget_configured(tmp_path, monkeypatch):
    """A schedule with budget_usd/budget_tokens configured additionally surfaces
    the spend rollup (spend_usd, spend_tokens, unreported_sessions,
    spend_is_partial). These keys are gated on a configured budget -- the
    base _SCHEDULE_DETAIL_KEYS gate above uses a schedule with no budget
    configured, so it's unaffected by this addition. Blessed deliberately
    here rather than left to silently drift into the pinned shape."""
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)

    async def _create() -> str:
        import lionhub.serve.daemon.services.schedules as schedules_mod

        created = await schedules_mod.create_schedule(
            {
                "name": f"gate-budget-{uuid.uuid4().hex[:8]}",
                "trigger_type": "cron",
                "cron_expr": "0 18 * * *",
                "action_kind": "agent",
                "action_prompt": "ping",
                "budget_usd": 5.0,
            }
        )
        return created["id"]

    schedule_id = run_async(_create())
    client = _make_client()

    r = client.get(f"/api/schedules/{schedule_id}")
    assert r.status_code == 200
    body = r.json()
    assert sorted(body.keys()) == sorted(
        [
            *_SCHEDULE_DETAIL_KEYS,
            "spend_usd",
            "spend_tokens",
            "unreported_sessions",
            "spend_is_partial",
        ]
    )
    assert body["spend_usd"] == 0.0
    assert body["spend_tokens"] == 0
    assert body["unreported_sessions"] == 0
    assert body["spend_is_partial"] is False


def test_schedules_detail_404_shape(tmp_path, monkeypatch):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.get("/api/schedules/does-not-exist")
    assert r.status_code == 404
    assert sorted(r.json().keys()) == ["detail"]


@pytest.mark.parametrize(
    "method,path_suffix",
    [
        ("patch", ""),
        ("delete", ""),
        ("post", "/enable"),
        ("post", "/disable"),
        ("post", "/trigger"),
    ],
)
def test_schedules_unknown_id_404_shape_across_mutation_routes(
    tmp_path, monkeypatch, method, path_suffix
):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    if method == "patch":
        kwargs = {"json": {"name": "x"}}
    elif path_suffix == "/disable":
        kwargs = {"json": {"reason": "planned maintenance"}}
    else:
        kwargs = {}
    r = getattr(client, method)(f"/api/schedules/does-not-exist{path_suffix}", **kwargs)
    assert r.status_code == 404
    assert sorted(r.json().keys()) == ["detail"]


# Success-path contracts for the same five mutation routes above. The 404
# parametrization only proves "unknown id is rejected"; it says nothing
# about what a successful call returns, so a handler's success shape could
# regress (e.g. PATCH's {"ok": True} silently becoming {}) without failing
# anything in this file. Each test creates its own schedule through the
# same temp-DB path the rest of the family uses, then pins the real response.


def test_schedules_patch_success_response_shape(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    r = client.patch(f"/api/schedules/{schedule_id}", json={"description": "gate patch"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "updated": ["description"]}

    # The write actually landed, not just an accepted-and-dropped no-op.
    detail = client.get(f"/api/schedules/{schedule_id}")
    assert detail.json()["description"] == "gate patch"


def test_schedules_patch_refuses_a_field_it_cannot_apply(tmp_path, monkeypatch):
    """The same regression one level down: accepted, dropped, reported ok.

    ``enabled`` is settable in the store and has its own routes, but is not on
    the PATCH model. Before this was forbidden the request answered 200 ok and
    changed nothing, so an operator disabling a schedule this way believed it
    was off while it kept firing.
    """
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    r = client.patch(f"/api/schedules/{schedule_id}", json={"enabled": False})
    assert r.status_code == 422
    assert "enabled" in r.text

    # And the schedule is untouched, rather than half-applied.
    detail = client.get(f"/api/schedules/{schedule_id}")
    assert detail.json()["enabled"] in (1, True)


def test_schedules_delete_success_response_shape(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    r = client.delete(f"/api/schedules/{schedule_id}")
    assert r.status_code == 200
    assert r.json() == {"ok": True}

    # The schedule is actually gone, not just acknowledged.
    assert client.get(f"/api/schedules/{schedule_id}").status_code == 404


def test_schedules_enable_success_response_shape(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    r = client.post(f"/api/schedules/{schedule_id}/enable")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "enabled": True}


def test_schedules_disable_success_response_shape(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    r = client.post(f"/api/schedules/{schedule_id}/disable", json={"reason": "planned maintenance"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "enabled": False}

    # The write actually landed: a disabled schedule reads back falsy.
    # SQLite has no native boolean -- the column round-trips as the
    # integer 0/1, not Python False/True.
    detail = client.get(f"/api/schedules/{schedule_id}")
    assert not detail.json()["enabled"]


@pytest.mark.parametrize("reason", ["", " ", "x" * 501])
def test_schedules_disable_refuses_an_unusable_reason(tmp_path, monkeypatch, reason):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    r = client.post(f"/api/schedules/{schedule_id}/disable", json={"reason": reason})

    assert r.status_code == 422
    # Refused before the write: the schedule is still enabled.
    detail = client.get(f"/api/schedules/{schedule_id}")
    assert detail.json()["enabled"]


@pytest.mark.parametrize("kwargs", [{}, {"json": {}}], ids=["no-body", "empty-body"])
def test_schedules_disable_without_a_reason_still_disables(tmp_path, monkeypatch, kwargs):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    r = client.post(f"/api/schedules/{schedule_id}/disable", **kwargs)

    assert r.status_code == 200
    assert r.json() == {"ok": True, "enabled": False}
    assert not client.get(f"/api/schedules/{schedule_id}").json()["enabled"]


def _latest_change(client, schedule_id: str) -> dict:
    return client.get(f"/api/schedules/{schedule_id}").json()["lifecycle"]["latest"]


def test_a_change_records_what_the_client_says_about_who_made_it(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    r = client.post(
        f"/api/schedules/{schedule_id}/disable",
        json={
            "reason": "planned maintenance",
            "origin": "cli",
            "actor": "agent:ops",
            "cwd": "/work/ops",
        },
    )
    assert r.status_code == 200
    disabled = _latest_change(client, schedule_id)
    assert (disabled["status"], disabled["actor"], disabled["source"]) == (
        "disabled",
        "agent:ops",
        "http",
    )
    assert disabled["reason_code"] == "schedule_definition.disabled.manual"
    assert disabled["reason_summary"] == "planned maintenance"
    assert disabled["metadata"]["provenance"] == {
        "origin": "cli",
        "submitting_cwd": "/work/ops",
        "actor_status": "available",
        "cwd_status": "available",
        "assurance": "client_reported",
        "failure_category": None,
    }

    r = client.post(f"/api/schedules/{schedule_id}/enable", json={"actor": "agent:ops"})
    assert r.status_code == 200
    enabled = _latest_change(client, schedule_id)
    assert (enabled["status"], enabled["actor"], enabled["source"]) == (
        "enabled",
        "agent:ops",
        "http",
    )
    assert enabled["metadata"]["provenance"] == {
        "origin": "http",
        "submitting_cwd": None,
        "actor_status": "available",
        "cwd_status": "unavailable",
        "assurance": "client_reported",
        "failure_category": "not_provided",
    }
    status = client.get(f"/api/schedules/{schedule_id}/status").json()
    # The status view says who last changed it with only what the CLI prints.
    assert status["last_change"] == {
        "status": "enabled",
        "actor": "agent:ops",
        "assurance": "client_reported",
        "reason_summary": enabled["reason_summary"],
        "created_at": enabled["created_at"],
    }


def test_a_change_that_says_nothing_records_that_nothing_was_said(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    assert client.post(f"/api/schedules/{schedule_id}/disable").status_code == 200

    disabled = _latest_change(client, schedule_id)
    assert (disabled["actor"], disabled["source"]) == (None, "http")
    assert disabled["reason_code"] == "schedule_definition.disabled.unspecified"
    assert disabled["metadata"]["provenance"] == {
        "origin": "http",
        "submitting_cwd": None,
        "actor_status": "unavailable",
        "cwd_status": "unavailable",
        "assurance": "unavailable",
        "failure_category": "not_provided",
    }


def test_a_stated_origin_is_client_reported_and_the_source_stays_the_route(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    r = client.post(f"/api/schedules/{schedule_id}/disable", json={"origin": "mcp"})
    assert r.status_code == 200

    disabled = _latest_change(client, schedule_id)
    assert (disabled["actor"], disabled["source"]) == (None, "http")
    assert disabled["metadata"]["provenance"] == {
        "origin": "mcp",
        "submitting_cwd": None,
        "actor_status": "unavailable",
        "cwd_status": "unavailable",
        "assurance": "client_reported",
        "failure_category": "not_provided",
    }


@pytest.mark.parametrize(
    "claims",
    [
        {"cwd": "relative/dir"},
        {"cwd": "  "},
        {"actor": ""},
        {"actor": "a" * 257},
        {"actor": "agent:ops\x1b[2J"},
        {"actor": "agent\u202eops"},
        {"cwd": "/srv/one\ntwo"},
        {"origin": "browser"},
        {"origin": "http"},
        {"assurance": "client_resolved"},
    ],
)
@pytest.mark.parametrize("action", ["disable", "enable"])
def test_an_unusable_claim_is_refused_before_the_write(tmp_path, monkeypatch, claims, action):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()
    if action == "enable":
        assert client.post(f"/api/schedules/{schedule_id}/disable").status_code == 200
    before = _latest_change(client, schedule_id)

    body = {"reason": "planned maintenance", **claims} if action == "disable" else claims
    r = client.post(f"/api/schedules/{schedule_id}/{action}", json=body)

    assert r.status_code == 422
    assert _latest_change(client, schedule_id) == before


def test_schedules_trigger_success_response_shape(tmp_path, monkeypatch):
    """scheduler.fire_now() is mocked out (a real fire spawns a background subprocess with no place in a response-shape pin), isolating the route handler's own success contract -- {'ok': True, 'run_id': ...} -- from the scheduler engine's fire machinery, covered elsewhere."""
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    from lionhub.orchestration.scheduler.engine import scheduler

    async def _fake_fire_now(_schedule_id: str) -> str:
        return "gate-fake-run-id"

    monkeypatch.setattr(scheduler, "fire_now", _fake_fire_now)

    r = client.post(f"/api/schedules/{schedule_id}/trigger")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "run_id": "gate-fake-run-id"}


def test_schedule_runs_list_response_shape(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    r = client.get(f"/api/schedules/{schedule_id}/runs")
    assert r.status_code == 200
    assert sorted(r.json().keys()) == ["has_next", "limit", "offset", "runs"]


def test_schedule_run_detail_404_shape(tmp_path, monkeypatch):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.get("/api/schedules/runs/does-not-exist")
    assert r.status_code == 404
    assert sorted(r.json().keys()) == ["detail"]


def test_schedule_status_response_shape(tmp_path, monkeypatch):
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    schedule_id = _create_gate_schedule(db_path)
    client = _make_client()

    r = client.get(f"/api/schedules/{schedule_id}/status")
    assert r.status_code == 200
    body = r.json()
    assert sorted(body.keys()) == ["exit_code", "last_change", "latest_run", "schedule"]
    change = body["last_change"]
    assert change is None or sorted(change) == [
        "actor",
        "assurance",
        "created_at",
        "reason_summary",
        "status",
    ]
    assert sorted(body["schedule"].keys()) == [
        "cron_expr",
        "enabled",
        "id",
        "interval_sec",
        "name",
        "next_fire_at",
        "trigger_type",
    ]
    assert body["latest_run"] is None
    assert body["exit_code"] == 2


def test_schedule_status_404_shape(tmp_path, monkeypatch):
    _patch_db(monkeypatch, tmp_path / "state.db")
    client = _make_client()

    r = client.get("/api/schedules/does-not-exist/status")
    assert r.status_code == 404
    assert sorted(r.json().keys()) == ["detail"]
