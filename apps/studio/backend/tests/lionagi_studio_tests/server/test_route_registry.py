# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for lionagi_studio.registry — decorator, registry mechanics, and live app integration."""

from __future__ import annotations

import pytest

fastapi = pytest.importorskip("fastapi", reason="studio extra not installed")

# Import app at module level so the lifespan routes (added by app.py at import
# time) are registered before the _isolated_registry fixture runs. Without this,
# a worker that first encounters a live-app test would import app.py AFTER the
# fixture cleared _ROUTES, resulting in an empty registry and missing routes.
from lionagi_studio.app import app as _live_app  # noqa: E402
from lionagi_studio.registry import iter_studio_routes as _iter_at_import  # noqa: E402

# Snapshot the populated registry at import time. app.py calls
# load_studio_route_modules() during the _live_app import above, so every
# migrated area is registered now — before the autouse fixture clears _ROUTES.
_AREAS_AT_IMPORT = {r.area for r in _iter_at_import()}
_KEYS_AT_IMPORT = [(r.path, r.method) for r in _iter_at_import()]
_ROUTES_AT_IMPORT = [
    (r.handler.__module__, r.method, r.path, r.area, r.tags) for r in _iter_at_import()
]

# Fixtures


@pytest.fixture(autouse=True)
def _isolated_registry():
    """Snapshot and restore the global registry around each test."""
    from lionagi_studio.registry import _DEDUP_KEYS, _ROUTES, _reset_registry

    saved_routes = list(_ROUTES)
    saved_keys = set(_DEDUP_KEYS)
    _reset_registry()
    yield
    _reset_registry()
    _ROUTES.extend(saved_routes)
    _DEDUP_KEYS.update(saved_keys)


# 1. studio_route registers a StudioRoute; handler is returned unchanged


def test_registration_stores_route_and_returns_original():
    from lionagi_studio.registry import _ROUTES, StudioRoute, studio_route

    async def my_handler() -> dict:
        return {}

    original_id = id(my_handler)
    result = studio_route("/test", method="GET", area="test_area")(my_handler)

    assert result is my_handler, "decorator must return the original handler unchanged"
    assert id(result) == original_id
    assert len(_ROUTES) == 1

    route = _ROUTES[0]
    assert isinstance(route, StudioRoute)
    assert route.path == "/test"
    assert route.method == "GET"
    assert route.area == "test_area"
    assert route.handler is my_handler
    assert route.order == 0


def test_registration_stores_all_passed_fields():
    from fastapi import Depends

    from lionagi_studio.registry import _ROUTES, studio_route

    def dep():
        pass

    async def handler() -> dict:
        return {}

    studio_route(
        "/full",
        method="POST",
        area="full_area",
        response_model=None,
        dependencies=[Depends(dep)],
        status_code=201,
        tags=["a", "b"],
        name="full_name",
        summary="A summary",
        description="A description",
        responses={201: {"description": "Created"}},
        include_in_schema=False,
    )(handler)

    route = _ROUTES[0]
    assert route.status_code == 201
    assert route.name == "full_name"
    assert route.summary == "A summary"
    assert route.description == "A description"
    assert route.include_in_schema is False
    assert route.tags == ("a", "b")
    assert isinstance(route.dependencies, tuple)
    assert len(route.dependencies) == 1


# 2. tags=None defaults to (area,); explicit tags preserved verbatim


def test_tags_none_defaults_to_area():
    from lionagi_studio.registry import _ROUTES, studio_route

    async def h() -> dict:
        return {}

    studio_route("/t1", method="GET", area="myarea")(h)
    assert _ROUTES[0].tags == ("myarea",)


def test_explicit_tags_preserved_verbatim_no_dedup():
    from lionagi_studio.registry import _ROUTES, studio_route

    async def h() -> dict:
        return {}

    studio_route("/t2", method="GET", area="myarea", tags=["shows", "shows"])(h)
    assert _ROUTES[0].tags == ("shows", "shows")


def test_explicit_empty_tags_preserved():
    from lionagi_studio.registry import _ROUTES, studio_route

    async def h() -> dict:
        return {}

    studio_route("/t3", method="GET", area="myarea", tags=[])(h)
    assert _ROUTES[0].tags == ()


# 3. iter_studio_routes returns immutable tuple sorted by order; area filter works


def test_iter_returns_tuple_sorted_by_order():
    from lionagi_studio.registry import iter_studio_routes, studio_route

    async def h1() -> dict:
        return {}

    async def h2() -> dict:
        return {}

    studio_route("/b", method="GET", area="x")(h2)
    studio_route("/a", method="GET", area="x")(h1)

    result = iter_studio_routes()
    assert isinstance(result, tuple)
    assert result[0].path == "/b"
    assert result[1].path == "/a"
    assert result[0].order < result[1].order


def test_iter_area_filter():
    from lionagi_studio.registry import iter_studio_routes, studio_route

    async def h1() -> dict:
        return {}

    async def h2() -> dict:
        return {}

    studio_route("/x1", method="GET", area="alpha")(h1)
    studio_route("/x2", method="GET", area="beta")(h2)

    alpha = iter_studio_routes(area="alpha")
    assert len(alpha) == 1
    assert alpha[0].area == "alpha"

    beta = iter_studio_routes(area="beta")
    assert len(beta) == 1
    assert beta[0].area == "beta"

    all_routes = iter_studio_routes()
    assert len(all_routes) == 2


def test_iter_returns_immutable_tuple():
    from lionagi_studio.registry import iter_studio_routes

    result = iter_studio_routes()
    assert isinstance(result, tuple)


# 4. Dedup guard raises on same (path, method, module, qualname)


def test_dedup_guard_raises_on_duplicate():
    from lionagi_studio.registry import studio_route

    async def handler() -> dict:
        return {}

    studio_route("/dup", method="GET", area="a")(handler)

    with pytest.raises(ValueError, match="Duplicate studio_route registration"):
        studio_route("/dup", method="GET", area="b")(handler)


def test_dedup_same_path_different_method_allowed():
    from lionagi_studio.registry import _ROUTES, studio_route

    async def get_h() -> dict:
        return {}

    async def post_h() -> dict:
        return {}

    studio_route("/dup2", method="GET", area="a")(get_h)
    studio_route("/dup2", method="POST", area="a")(post_h)
    assert len(_ROUTES) == 2


# 5. load_studio_route_modules registers every migrated area (phase 1+)

_MIGRATED_AREAS = {
    "casts",
    "runs",
    "engine-runs",
    "definitions",
    "agents",
    "playbooks",
    "shows",
    "skills",
    "plugins",
    "mcp",
    "teams",
    "invocations",
    "launches",
    "projects",
    "identity",
    "pairing",
    "engine-defs",
    "workflow-defs",
    "sessions",
    "operator",
    "approvals",
    "admin",
    "schedules",
    "dispatch",
    "tasks",
    "stats",
    "attention",
    "hooks",
}


def test_load_studio_route_modules_registers_all_areas():
    # Asserted against the import-time snapshot: the autouse fixture clears
    # _ROUTES in the test body and the area modules are already cached, so a
    # re-import here is a no-op. The contract that matters is that importing
    # the app wired every migrated area onto the registry.
    assert _AREAS_AT_IMPORT == _MIGRATED_AREAS, (
        f"registered areas drifted: missing={_MIGRATED_AREAS - _AREAS_AT_IMPORT}, "
        f"unexpected={_AREAS_AT_IMPORT - _MIGRATED_AREAS}"
    )


def test_loaded_registry_has_no_duplicate_routes():
    # Re-invoking load is idempotent (module caching + _DEDUP_KEYS); the
    # observable invariant is that no (path, method) pair is registered twice.
    from lionagi_studio.registry import load_studio_route_modules

    load_studio_route_modules()  # must not raise on a second call
    assert len(_KEYS_AT_IMPORT) == len(set(_KEYS_AT_IMPORT)), "duplicate (path, method) in registry"


# The area each route module registers under. A route's area selects it in
# iter_studio_routes(area=...) and, unless the route passes its own tags, is
# its only OpenAPI tag.
_MODULE_AREAS = {
    "lionagi_studio.services.agents": "agents",
    "lionagi_studio.services.approvals": "approvals",
    "lionagi_studio.services.attention": "attention",
    "lionagi_studio.services.attention_board": "attention",
    "lionagi_studio.services.casts": "casts",
    "lionagi_studio.services.definitions": "definitions",
    "lionagi_studio.services.engine_defs": "engine-defs",
    "lionagi_studio.services.hooks_library": "hooks",
    "lionagi_studio.services.mcp_servers": "mcp",
    "lionagi_studio.services.operator": "operator",
    "lionagi_studio.services.operator_hooks": "operator",
    "lionagi_studio.services.playbooks": "playbooks",
    "lionagi_studio.services.plugins": "plugins",
    "lionagi_studio.services.projects": "projects",
    "lionagi_studio.services.run_tags": "sessions",
    "lionagi_studio.services.shows": "shows",
    "lionagi_studio.services.skills": "skills",
    "lionagi_studio.services.stats": "stats",
    "lionagi_studio.services.teams": "teams",
    "lionagi_studio.services.workflow_defs": "workflow-defs",
    "lionhub.serve.daemon.services.admin": "admin",
    "lionhub.serve.daemon.services.dispatch": "dispatch",
    "lionhub.serve.daemon.services.engine_runs": "engine-runs",
    "lionhub.serve.daemon.services.identity": "identity",
    "lionhub.serve.daemon.services.invocations": "invocations",
    "lionhub.serve.daemon.services.launches": "launches",
    "lionhub.serve.daemon.services.pairing": "pairing",
    "lionhub.serve.daemon.services.run_resume": "runs",
    "lionhub.serve.daemon.services.runs": "runs",
    "lionhub.serve.daemon.services.schedules": "schedules",
    "lionhub.serve.daemon.services.sessions": "sessions",
    "lionhub.serve.daemon.services.tasks": "tasks",
}

# Every route whose tags differ from the default (area,).
_NON_DEFAULT_TAGS = {
    ("GET", "/artifacts/by-session/{session_id}"): ("artifacts",),
    ("GET", "/artifacts/{artifact_id}"): ("artifacts",),
    ("GET", "/identity"): (),
    ("GET", "/schedules/runs/{run_id}"): ("schedules", "schedule-runs"),
    ("GET", "/stats"): (),
    ("GET", "/stats/activity"): (),
    ("GET", "/stats/spend"): (),
    ("GET", "/stats/spend/rollup"): (),
    ("POST", "/studio/disconnect"): (),
    ("POST", "/studio/pair"): (),
    ("POST", "/studio/pairing-codes"): (),
}


def test_every_route_carries_its_module_area_and_pinned_tags():
    modules = {module for module, *_ in _ROUTES_AT_IMPORT}
    assert modules == set(_MODULE_AREAS), (
        f"route modules drifted: missing={set(_MODULE_AREAS) - modules}, "
        f"unexpected={modules - set(_MODULE_AREAS)}"
    )
    wrong_area = [
        (module, method, path, area)
        for module, method, path, area, _tags in _ROUTES_AT_IMPORT
        if area != _MODULE_AREAS[module]
    ]
    assert not wrong_area, f"routes outside their module's area: {wrong_area}"
    non_default = {
        (method, path): tags
        for _module, method, path, area, tags in _ROUTES_AT_IMPORT
        if tags != (area,)
    }
    assert non_default == _NON_DEFAULT_TAGS


# 6. Live app still exposes its full route table (behavior-preservation gate)


def test_live_app_health_route_present():
    paths = {getattr(r, "path", None) for r in _live_app.routes}
    assert "/health" in paths


def test_live_app_stats_route_present():
    paths = {getattr(r, "path", None) for r in _live_app.routes}
    assert "/api/stats" in paths


def test_live_app_identity_route_present():
    paths = {getattr(r, "path", None) for r in _live_app.routes}
    assert "/api/identity" in paths


def test_live_app_projects_route_present():
    paths = {getattr(r, "path", None) for r in _live_app.routes}
    assert "/api/projects/" in paths


def test_live_app_sessions_signals_route_present():
    paths = {getattr(r, "path", None) for r in _live_app.routes}
    assert "/api/sessions/{session_id}/signals" in paths


def test_legacy_bypass_permission_leo_routes_are_not_mounted():
    paths = {getattr(r, "path", None) for r in _live_app.routes}
    assert not any(path and path.startswith("/api/leo") for path in paths)


@pytest.fixture
def route_import_package(tmp_path, monkeypatch):
    import sys

    name = "_studio_route_import_case"
    root = tmp_path / name
    root.mkdir()
    (root / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    yield name, root
    for module_name in tuple(sys.modules):
        if module_name == name or module_name.startswith(name + "."):
            sys.modules.pop(module_name, None)


def test_route_loading_uses_the_shared_importer_in_registration_order(
    route_import_package, monkeypatch
):
    from lionagi.ln import import_module
    from lionagi_studio import registry
    from lionhub.serve.daemon import routes

    name, root = route_import_package
    for leaf in ("first", "second"):
        (root / f"{leaf}.py").write_text(
            "from lionagi_studio.registry import studio_route\n"
            f"@studio_route('/{leaf}', method='GET', area='import-case')\n"
            "async def handler():\n"
            "    return {}\n",
            encoding="utf-8",
        )
    targets = (name + ".first", name + ".second")
    monkeypatch.setattr(registry, "DAEMON_ROUTE_MODULES", ())
    monkeypatch.setattr(
        registry,
        "_STUDIO_ROUTE_MODULES",
        tuple(routes.RouteModule(i, t) for i, t in enumerate(targets)),
    )
    bound_importer = routes.import_module
    calls = []

    def observed_import(module_name, *args, **kwargs):
        calls.append((module_name, args, kwargs))
        return import_module(module_name, *args, **kwargs)

    monkeypatch.setattr(routes, "import_module", observed_import)
    registry.load_studio_route_modules()
    registry.load_studio_route_modules()

    routes = registry.iter_studio_routes()
    assert [route.path for route in routes] == ["/first", "/second"]
    assert [route.order for route in routes] == [0, 1]
    assert [route.handler.__module__ for route in routes] == list(targets)
    assert bound_importer is import_module
    assert [call[0] for call in calls] == [*targets, *targets]
    assert all(not args and kwargs.get("import_name") is None for _, args, kwargs in calls)


@pytest.mark.parametrize("error_kind", ["ordinary", "subclass", "missing"])
def test_route_import_failure_preserves_diagnostics_and_stops_later_registration(
    route_import_package, monkeypatch, error_kind
):
    import sys
    import types

    from lionagi_studio import registry
    from lionhub.serve.daemon import routes

    name, root = route_import_package

    class RouteImportError(ImportError):
        pass

    error_type = {
        "ordinary": ImportError,
        "subclass": RouteImportError,
        "missing": ModuleNotFoundError,
    }[error_kind]
    original = error_type("route initialization failed", name="route_dependency", path="routes.py")
    state = types.ModuleType(name + ".state")
    state.error = original
    monkeypatch.setitem(sys.modules, state.__name__, state)
    for leaf in ("before", "after"):
        (root / f"{leaf}.py").write_text(
            "from lionagi_studio.registry import studio_route\n"
            f"@studio_route('/{leaf}', method='GET', area='import-case')\n"
            "async def handler():\n"
            "    return {}\n",
            encoding="utf-8",
        )
    target = name + ".broken"
    (root / "broken.py").write_text("from .state import error\nraise error\n", encoding="utf-8")
    monkeypatch.setattr(registry, "DAEMON_ROUTE_MODULES", ())
    monkeypatch.setattr(
        registry,
        "_STUDIO_ROUTE_MODULES",
        tuple(
            routes.RouteModule(i, m)
            for i, m in enumerate((name + ".before", target, name + ".after"))
        ),
    )

    with pytest.raises(ImportError) as caught:
        registry.load_studio_route_modules()

    assert [route.path for route in registry.iter_studio_routes()] == ["/before"]
    assert target not in sys.modules
    assert name + ".after" not in sys.modules
    if error_kind == "missing":
        assert caught.value is original
        assert caught.value.name == "route_dependency"
        assert caught.value.path == "routes.py"
        assert caught.value.msg == "route initialization failed"
    else:
        assert type(caught.value) is ImportError
        assert str(caught.value) == f"Failed to import module {target}: {original}"
        assert caught.value.msg == str(caught.value)
        assert caught.value.name is None
        assert caught.value.path is None
        assert caught.value.__cause__ is original
