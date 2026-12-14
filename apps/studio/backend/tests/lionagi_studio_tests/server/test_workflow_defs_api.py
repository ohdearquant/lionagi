# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for the workflow_defs Studio API."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import lionhub.state.db as state_db_mod
from tests._state_path_fixtures import temp_db_path_without_url as temp_db_path_without_url

aiosqlite = pytest.importorskip("aiosqlite", reason="aiosqlite not installed")
pytest.importorskip("fastapi", reason="studio extra not installed")


def _spec(**overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "version": 1,
        "nodes": [
            {"id": "n1", "kind": "input", "label": "Input", "pos": {"x": 0, "y": 0}},
            {
                "id": "n2",
                "kind": "engine",
                "label": "Research",
                "pos": {"x": 200, "y": 0},
                "config": {"engine_def_id": "def-1"},
            },
        ],
        "edges": [{"id": "e1", "from": "n1", "to": "n2"}],
        "inputs": ["query"],
        "outputs": ["report"],
    }
    spec.update(overrides)
    return spec


@pytest.fixture
def patched_svc(tmp_path: Path, monkeypatch):
    import lionagi_studio.services.workflow_defs as svc
    import lionhub.state.db as db_mod

    db_path = tmp_path / "state.db"
    monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", db_path)
    monkeypatch.setattr(db_mod, "DEFAULT_DB_PATH", db_path)
    return svc, db_path


async def test_list_returns_empty_when_db_absent(patched_svc):
    svc, _ = patched_svc
    assert await svc.list_workflow_defs() == []


async def test_create_and_list(patched_svc):
    svc, _ = patched_svc
    result = await svc.create_workflow_def({"name": "my-flow", "spec_json": _spec()})
    assert "id" in result
    rows = await svc.list_workflow_defs()
    assert any(r["name"] == "my-flow" for r in rows)


async def test_create_without_spec(patched_svc):
    svc, _ = patched_svc
    result = await svc.create_workflow_def({"name": "empty-flow"})
    row = await svc.get_workflow_def(result["id"])
    assert row is not None
    assert row["spec_json"] is None


async def test_spec_round_trips_as_object(patched_svc):
    svc, _ = patched_svc
    result = await svc.create_workflow_def({"name": "rt-flow", "spec_json": _spec()})
    row = await svc.get_workflow_def(result["id"])
    assert row["spec_json"] == _spec()


async def test_create_empty_name_raises(patched_svc):
    svc, _ = patched_svc
    with pytest.raises(ValueError, match="name"):
        await svc.create_workflow_def({"name": "   "})


async def test_create_name_conflict_raises(patched_svc):
    svc, _ = patched_svc
    await svc.create_workflow_def({"name": "dup-flow"})
    with pytest.raises(svc.NameConflictError, match="already exists"):
        await svc.create_workflow_def({"name": "dup-flow"})


async def test_bad_version_raises(patched_svc):
    svc, _ = patched_svc
    with pytest.raises(ValueError, match="version"):
        await svc.create_workflow_def({"name": "unsupported", "spec_json": _spec(version=3)})


async def test_bad_node_kind_raises(patched_svc):
    svc, _ = patched_svc
    spec = _spec()
    spec["nodes"][0]["kind"] = "teleport"
    with pytest.raises(ValueError, match="invalid kind"):
        await svc.create_workflow_def({"name": "badkind", "spec_json": spec})


async def test_spec_level_base_dir_rejected_at_create(patched_svc):
    """base_dir is a run-level input, never a spec field: a def
    that could pin its own containment root would defeat cwd containment."""
    svc, _ = patched_svc
    spec = _spec(base_dir="/tmp/whatever")
    with pytest.raises(ValueError, match="base_dir"):
        await svc.create_workflow_def({"name": "hostile-base-dir", "spec_json": spec})


async def test_spec_level_base_dir_rejected_at_update(patched_svc):
    svc, _ = patched_svc
    created = await svc.create_workflow_def({"name": "later-hostile", "spec_json": _spec()})
    spec = _spec(base_dir="/tmp/whatever")
    with pytest.raises(ValueError, match="base_dir"):
        await svc.update_workflow_def(created["id"], {"spec_json": spec})


async def test_duplicate_node_id_raises(patched_svc):
    svc, _ = patched_svc
    spec = _spec()
    spec["nodes"][1]["id"] = "n1"
    spec["edges"] = []
    with pytest.raises(ValueError, match="duplicate node id"):
        await svc.create_workflow_def({"name": "dupnode", "spec_json": spec})


async def test_dangling_edge_raises(patched_svc):
    svc, _ = patched_svc
    spec = _spec()
    spec["edges"][0]["to"] = "missing"
    with pytest.raises(ValueError, match="unknown node"):
        await svc.create_workflow_def({"name": "dangling", "spec_json": spec})


async def test_non_numeric_pos_raises(patched_svc):
    svc, _ = patched_svc
    spec = _spec()
    spec["nodes"][0]["pos"] = {"x": "left", "y": 0}
    with pytest.raises(ValueError, match="pos"):
        await svc.create_workflow_def({"name": "badpos", "spec_json": spec})


async def test_update_spec_and_name(patched_svc):
    svc, _ = patched_svc
    result = await svc.create_workflow_def({"name": "upd-flow", "spec_json": _spec()})
    new_spec = _spec(outputs=["summary"])
    ok = await svc.update_workflow_def(result["id"], {"name": "renamed", "spec_json": new_spec})
    assert ok is True
    row = await svc.get_workflow_def(result["id"])
    assert row["name"] == "renamed"
    assert row["spec_json"]["outputs"] == ["summary"]


async def test_update_missing_returns_false(patched_svc):
    svc, _ = patched_svc
    await svc.create_workflow_def({"name": "seed"})
    assert await svc.update_workflow_def("nonexistent", {"description": "x"}) is False


async def test_update_invalid_spec_raises(patched_svc):
    svc, _ = patched_svc
    result = await svc.create_workflow_def({"name": "inv-upd", "spec_json": _spec()})
    with pytest.raises(ValueError, match="version"):
        await svc.update_workflow_def(result["id"], {"spec_json": {"version": 9}})


async def test_delete(patched_svc):
    svc, _ = patched_svc
    result = await svc.create_workflow_def({"name": "del-flow"})
    assert await svc.delete_workflow_def(result["id"]) is True
    head = await svc.get_workflow_def(result["id"])
    assert head["id"] == result["id"]
    assert head["revision"] == 1
    assert await svc.list_workflow_defs() == []
    assert await svc.update_workflow_def(result["id"], {"description": "hidden"}) is False
    assert await svc.delete_workflow_def(result["id"]) is False


def test_route_registration():
    from lionagi_studio.registry import iter_studio_routes, load_studio_route_modules

    load_studio_route_modules()
    paths = {(r.method, r.path) for r in iter_studio_routes(area="workflow-defs")}
    assert ("GET", "/workflow-defs/") in paths
    assert ("POST", "/workflow-defs/") in paths
    assert ("GET", "/workflow-defs/{def_id}") in paths
    assert ("PUT", "/workflow-defs/{def_id}") in paths
    assert ("DELETE", "/workflow-defs/{def_id}") in paths
    assert ("POST", "/workflow-defs/{def_id}/run") in paths


# gate-kind removal


async def test_gate_kind_rejected_at_create(patched_svc):
    svc, _ = patched_svc
    spec = _spec()
    spec["nodes"][0]["kind"] = "gate"
    with pytest.raises(ValueError, match="invalid kind"):
        await svc.create_workflow_def({"name": "gate-create", "spec_json": spec})


async def test_gate_node_load_guard_names_the_node(patched_svc):
    """A legacy row saved before the validator change fails GET with an actionable error."""
    svc, _ = patched_svc
    # Seed the db/tables, then write a legacy row directly (bypassing
    # _validate_spec, which now rejects 'gate' — this simulates data saved
    # before the kind was removed).
    await svc.create_workflow_def({"name": "seed"})

    import time
    import uuid

    from fastapi import HTTPException

    from lionhub.state.db import StateDB

    spec = _spec()
    spec["nodes"][0]["kind"] = "gate"
    def_id = uuid.uuid4().hex[:12]
    now = time.time()
    async with StateDB() as db:
        await db.create_workflow_def(
            {
                "id": def_id,
                "name": "legacy-gate",
                "description": None,
                "spec_json": spec,
                "created_at": now,
                "updated_at": now,
            }
        )

    with pytest.raises(HTTPException) as exc_info:
        await svc.get_workflow_def_route(def_id)
    assert exc_info.value.status_code == 422
    assert "n1" in str(exc_info.value.detail)
    assert "gate" in str(exc_info.value.detail)

    # A read by revision or by hash serves the same stored spec, so it is refused the same way.
    async with StateDB() as db:
        stored = await db.get_workflow_def(def_id)
    for pin in ({"revision": stored["revision"]}, {"content_hash": stored["content_hash"]}):
        with pytest.raises(HTTPException) as exc_info:
            await svc.get_workflow_def_route(def_id, **pin)
        assert exc_info.value.status_code == 422
        assert "n1" in str(exc_info.value.detail)


async def test_version_two_gate_is_readable_at_head_and_by_historical_pin(patched_svc):
    svc, _ = patched_svc
    spec = _spec(version=2, inputs={}, outputs={})
    spec["nodes"][1].update(kind="gate", config={"role": "reviewer", "prompt": "Review"})
    created = await svc.create_workflow_def({"name": "gate-history", "spec_json": spec})
    def_id = created["id"]
    head = await svc.get_workflow_def_route(def_id)
    assert head["spec_json"] == spec

    assert await svc.update_workflow_def(def_id, {"spec_json": _spec()})
    assert (await svc.get_workflow_def_route(def_id))["spec_json"] == _spec()
    assert await svc.delete_workflow_def(def_id)
    for pin in ({"revision": head["revision"]}, {"content_hash": head["content_hash"]}):
        historical = await svc.get_workflow_def_route(def_id, **pin)
        assert historical["id"] == head["revision_id"]
        assert historical["spec_json"] == spec


# chat node config (WorkflowChatConfig)


def _spec_with_chat(config: dict[str, Any]) -> dict[str, Any]:
    spec = _spec()
    spec["nodes"].append(
        {"id": "n3", "kind": "chat", "label": "Chat", "pos": {"x": 100, "y": 0}, "config": config}
    )
    return spec


async def test_chat_node_missing_prompt_raises(patched_svc):
    svc, _ = patched_svc
    with pytest.raises(ValueError, match="prompt"):
        await svc.create_workflow_def({"name": "nochatprompt", "spec_json": _spec_with_chat({})})


async def test_chat_node_non_string_prompt_raises(patched_svc):
    svc, _ = patched_svc
    spec = _spec_with_chat({"prompt": 5})
    with pytest.raises(ValueError, match="prompt"):
        await svc.create_workflow_def({"name": "badprompt", "spec_json": spec})


async def test_chat_node_non_string_model_raises(patched_svc):
    svc, _ = patched_svc
    spec = _spec_with_chat({"prompt": "hi", "model": 5})
    with pytest.raises(ValueError, match="model"):
        await svc.create_workflow_def({"name": "badmodel", "spec_json": spec})


async def test_chat_node_bare_model_rejected_at_write(patched_svc):
    """A bare (non provider-prefixed) config.model must fail to save — it
    silently binds to the default provider at runtime otherwise."""
    svc, _ = patched_svc
    spec = _spec_with_chat({"prompt": "hi", "model": "gpt-4"})
    with pytest.raises(ValueError, match="n3") as exc_info:
        await svc.create_workflow_def({"name": "baremodel", "spec_json": spec})
    assert "provider/model" in str(exc_info.value) or "provider-prefixed" in str(exc_info.value)


async def test_chat_node_valid_config_passes(patched_svc):
    svc, _ = patched_svc
    spec = _spec_with_chat({"prompt": "hi", "model": "openai/gpt-4"})
    result = await svc.create_workflow_def({"name": "goodchat", "spec_json": spec})
    assert "id" in result


async def test_chat_node_no_model_passes(patched_svc):
    svc, _ = patched_svc
    spec = _spec_with_chat({"prompt": "hi"})
    result = await svc.create_workflow_def({"name": "nomodelchat", "spec_json": spec})
    assert "id" in result


# edge condition field (WorkflowEdge.condition)


async def test_edge_condition_empty_string_raises(patched_svc):
    svc, _ = patched_svc
    spec = _spec()
    spec["edges"][0]["condition"] = "   "
    with pytest.raises(ValueError, match="condition"):
        await svc.create_workflow_def({"name": "badcond", "spec_json": spec})


async def test_edge_condition_non_string_raises(patched_svc):
    svc, _ = patched_svc
    spec = _spec()
    spec["edges"][0]["condition"] = 42
    with pytest.raises(ValueError, match="condition"):
        await svc.create_workflow_def({"name": "badcond2", "spec_json": spec})


async def test_edge_condition_valid_string_passes(patched_svc):
    svc, _ = patched_svc
    spec = _spec()
    spec["edges"][0]["condition"] = "result == 'go'"
    result = await svc.create_workflow_def({"name": "goodcond", "spec_json": spec})
    assert "id" in result


async def test_revisions_remain_readable_after_delete_and_recreate(patched_svc):
    from lionhub.state.db import StateDB

    svc, _ = patched_svc
    original = _spec()
    created = await svc.create_workflow_def({"name": "history", "spec_json": original})
    def_id = created["id"]
    first = await svc.get_workflow_def(def_id)
    assert first["revision"] == 1
    async with StateDB() as db:
        changed = _spec(outputs=["second"])
        assert await db.update_workflow_def(def_id, spec_json=changed, expected_revision=1) == 2
        assert await db.update_workflow_def(def_id, spec_json=dict(reversed(changed.items()))) == 2
        assert await db.update_workflow_def(def_id, spec_json=original) == 3
        second = await db.get_workflow_def(def_id, revision=2)
        assert second["spec_json"] == changed
        assert second["content_hash"] != first["content_hash"]
        assert (await db.get_workflow_def(def_id, revision=3))["content_hash"] == first[
            "content_hash"
        ]
        assert (await db.get_workflow_def(def_id, content_hash=first["content_hash"]))[
            "revision"
        ] == 3
        assert (await db.get_workflow_def(def_id, content_hash=second["content_hash"])) == second
        assert await db.delete_workflow_def(def_id)
        assert await db.get_workflow_def_by_name("history") is None
        replacement = await svc.create_workflow_def({"name": "history", "spec_json": changed})
        assert replacement["id"] != def_id
        deleted_head = await db.get_workflow_def(def_id)
        assert deleted_head["revision"] == 3
        assert deleted_head["spec_json"] == original
        assert deleted_head["content_hash"] == first["content_hash"]
        assert await db.resolve_workflow_revision(def_id) is None
        assert (await db.get_workflow_def_by_name("history"))["id"] == replacement["id"]
        assert await db.get_workflow_def(def_id, revision=2) == second
        assert (await db.get_workflow_def(def_id, content_hash=first["content_hash"]))[
            "revision"
        ] == 3
        assert (
            await db.get_workflow_def(replacement["id"], content_hash=first["content_hash"]) is None
        )
        historical = await db.get_workflow_revision(second["id"])
        assert historical["spec_json"] == changed
        assert historical["workflow_def_id"] == def_id


async def test_revision_metadata_is_kept_only_with_a_new_revision(patched_svc):
    from lionhub.state.db import StateDB

    svc, _ = patched_svc
    created = await svc.create_workflow_def({"name": "metadata", "spec_json": _spec()})
    def_id = created["id"]
    changed = _spec(outputs=["second"])
    async with StateDB() as db:
        assert await db.update_workflow_def(def_id, spec_json=changed, message="first") == 2
        # A name edit and a resent graph keep revision 2, so their metadata is ignored.
        assert await db.update_workflow_def(def_id, name="renamed", message="ignored") == 2
        assert (
            await db.update_workflow_def(
                def_id, spec_json=changed, message="ignored", source_kind="playbook"
            )
            == 2
        )
    saved = await svc.update_workflow_def_route(
        def_id, svc.UpdateWorkflowDefRequest(description="edited", message="ignored")
    )
    assert saved == {"ok": True, "revision": 2}
    head = await svc.get_workflow_def(def_id)
    assert (head["name"], head["description"], head["revision"]) == ("renamed", "edited", 2)
    async with StateDB() as db:
        revision = await db.get_workflow_revision(head["revision_id"])
    assert revision["message"] == "first"
    assert revision["source_kind"] is None


def _workflow_http():
    import httpx

    from lionagi_studio.app import app

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1:8765",
        headers={"Content-Type": "application/json"},
    )


@pytest.mark.parametrize(
    ("action", "raw", "location"),
    [
        ("create", rb'{"name":"first","na\u006de":"second"}', ["name"]),
        ("create", rb'{"name":"new","a":true,"\u0061":true}', ["a"]),
        (
            "create",
            rb'{"name":"new","spec_json":{"version":1,"a":1,"\u0061":2}}',
            ["spec_json", "a"],
        ),
        (
            "update",
            rb'{"expected_revision":8,"expected_\u0072evision":1,"name":"renamed"}',
            ["expected_revision"],
        ),
        (
            "update",
            rb'{"spec_json":{"version":1,"nodes":[{"id":"a","kind":"input","id":"b"}]}}',
            ["spec_json", "nodes", 0, "id"],
        ),
        (
            "check-run",
            rb'{"inputs":{"a":"private","\u0061":"same"}}',
            ["inputs", "a"],
        ),
        (
            "check-run",
            rb'{"expected_profiles":{"n":{"a":0,"\u0061":0}}}',
            ["expected_profiles", "n", "a"],
        ),
        (
            "run",
            rb'{"expected_spec":{"nodes":[{},{"a":false,"\u0061":true}]}}',
            ["expected_spec", "nodes", 1, "a"],
        ),
        (
            "run",
            rb'{"expected_profiles":{},"expected_\u0070rofiles":{}}',
            ["expected_profiles"],
        ),
        (
            "run",
            rb'{"inputs":{"a":0,"b":[{"a":"private","\u0061":"private"}]}}',
            ["inputs", "b", 0, "a"],
        ),
    ],
    ids=[
        "escaped-name",
        "ignored-equal",
        "create-spec",
        "revision",
        "update-node",
        "check-inputs",
        "check-profile",
        "run-expected-spec",
        "run-profiles",
        "run-inputs",
    ],
)
async def test_repeated_workflow_name_refused_before_effects(
    patched_svc, monkeypatch, action, raw, location
):
    await _assert_body_refusal(
        patched_svc, monkeypatch, action, raw, location, "Duplicate JSON name"
    )


@pytest.mark.parametrize(
    ("action", "raw", "location", "message"),
    [
        ("create", b'{"name":"private\xff"}', [], "Expected UTF-8 JSON"),
        ("update", b'{"name":"\xed\xa0\x80"}', [], "Expected UTF-8 JSON"),
        ("create", '{"name":"wide"}'.encode("utf-16"), [], "Expected UTF-8 JSON"),
        ("run", '{"inputs":{}}'.encode("utf-32"), [], "Expected UTF-8 JSON"),
        ("create", rb'{"name":"private\ud800"}', ["name"], "Expected Unicode scalar values"),
        (
            "update",
            rb'{"spec_json":{"nodes":[{"id":"\udfff"}]}}',
            ["spec_json", "nodes", 0, "id"],
            "Expected Unicode scalar values",
        ),
        (
            "check-run",
            rb'{"inputs":{"private\udc00":1}}',
            ["inputs"],
            "Invalid Unicode object name",
        ),
        (
            "run",
            rb'{"expected_profiles":{"n":{"private\udbff":0}}}',
            ["expected_profiles", "n"],
            "Invalid Unicode object name",
        ),
        (
            "update",
            rb'{"spec_json":{"inputs":{"n":{"default":NaN}}}}',
            ["spec_json", "inputs", "n", "default"],
            "Expected a finite JSON number",
        ),
        (
            "create",
            rb'{"name":"new","spec_json":{"inputs":{"n":{"default":1e999}}}}',
            ["spec_json", "inputs", "n", "default"],
            "Expected a finite JSON number",
        ),
        (
            "check-run",
            rb'{"expected_spec":{"n":Infinity}}',
            ["expected_spec", "n"],
            "Expected a finite JSON number",
        ),
        (
            "run",
            rb'{"inputs":{"n":[-Infinity]}}',
            ["inputs", "n", 0],
            "Expected a finite JSON number",
        ),
        ("check-run", rb'{"inputs":{"n":1e999}}', ["inputs", "n"], "Expected a finite JSON number"),
        ("run", rb'{"inputs":{"n":-1e999}}', ["inputs", "n"], "Expected a finite JSON number"),
    ],
    ids=[
        "invalid-byte",
        "encoded-surrogate",
        "utf16",
        "utf32",
        "high",
        "low",
        "low-key",
        "high-key",
        "nan-default",
        "overflow-default",
        "infinity",
        "negative-infinity",
        "overflow",
        "negative-overflow",
    ],
)
async def test_invalid_workflow_scalar_refused_before_effects(
    patched_svc, monkeypatch, action, raw, location, message
):
    await _assert_body_refusal(patched_svc, monkeypatch, action, raw, location, message)


async def _assert_body_refusal(patched_svc, monkeypatch, action, raw, location, message):
    from unittest.mock import AsyncMock

    from lionagi_studio.services import workflow_run

    svc, _ = patched_svc
    execute = AsyncMock(return_value={"ready": True})
    monkeypatch.setattr(workflow_run, "run_workflow_def", execute)
    created = await svc.create_workflow_def({"name": "original", "spec_json": _spec()})
    def_id = created["id"]
    before = await svc.list_workflow_defs()
    head = await svc.get_workflow_def(def_id)
    first = await svc.get_workflow_def(def_id, revision=1)
    assert head and first
    path = "/api/workflow-defs/"
    if action != "create":
        path += def_id
    if action in ("run", "check-run"):
        path += "/" + action
    async with _workflow_http() as client:
        response = await client.request("PUT" if action == "update" else "POST", path, content=raw)
    assert response.status_code == 422
    assert response.json() == {
        "detail": [{"loc": ["body", *location], "msg": message, "type": "value_error"}]
    }
    execute.assert_not_called()
    assert await svc.list_workflow_defs() == before
    assert await svc.get_workflow_def(def_id) == head
    assert await svc.get_workflow_def(def_id, revision=1) == first
    assert await svc.get_workflow_def(def_id, revision=2) is None
    async with state_db_mod.StateDB() as db:
        assert await db.list_sessions() == []


async def test_workflow_mappings_reject_invalid_scalars_before_effects(patched_svc, monkeypatch):
    from unittest.mock import AsyncMock

    from lionagi_studio.services import workflow_run
    from lionagi_studio.services.workflow_compile import WorkflowCompileError

    svc, _ = patched_svc
    created = await svc.create_workflow_def({"name": "original", "spec_json": _spec()})
    def_id = created["id"]
    head = await svc.get_workflow_def(def_id)
    with pytest.raises(ValueError, match="Unicode"):
        await svc.create_workflow_def({"name": "private\ud800"})
    with pytest.raises(ValueError, match="finite"):
        await svc.update_workflow_def(def_id, {"spec_json": _spec(x=float("nan"))})
    assert await svc.get_workflow_def(def_id) == head
    assert await svc.get_workflow_def(def_id, revision=2) is None
    setup = AsyncMock(side_effect=AssertionError("invalid input started a session"))
    monkeypatch.setattr(workflow_run, "_setup_run_persist", setup)
    for options in (
        {"inputs": {"query": "private\udc00"}},
        {"_expected_spec": {"x": "private\ud800"}},
        {"_expected_profiles": {"private\ud800": {}}},
        {"base_dir": "private\ud800"},
    ):
        with pytest.raises(WorkflowCompileError, match="Unicode") as caught:
            await workflow_run.run_workflow_def(def_id, **options)
        assert "private" not in caught.value.message
    setup.assert_not_awaited()


async def test_workflow_integer_and_rounded_decimal_have_different_hashes(patched_svc):
    from hashlib import sha256

    exact = b'{"value":9007199254740993,"version":1}'
    rounded = b'{"value":9007199254740992,"version":1}'
    decimal = b'{"value":9007199254740993.0,"version":1}'
    async with _workflow_http() as client:
        created = await client.post(
            "/api/workflow-defs/", content=b'{"name":"numbers","spec_json":' + exact + b"}"
        )
        assert created.status_code == 201
        path = f"/api/workflow-defs/{created.json()['id']}"
        first = (await client.get(path)).json()
        assert first["spec_json"]["value"] == 9007199254740993
        assert first["content_hash"] == sha256(exact).hexdigest()
        for body in (decimal, rounded):
            result = await client.put(path, content=b'{"spec_json":' + body + b"}")
            assert result.status_code == 200 and result.json()["revision"] == 2
            head = (await client.get(path)).json()
            assert head["spec_json"]["value"] == 9007199254740992
            assert head["content_hash"] == sha256(rounded).hexdigest()
        old = (await client.get(path, params={"content_hash": first["content_hash"]})).json()
        assert old["spec_json"] == first["spec_json"] and old["revision"] == 1


async def test_workflow_escape_pair_and_literal_have_one_revision(patched_svc):
    import json

    globe = "\U0001f310"
    values = {globe: [globe, 0, -0.0, 0.125], "é": 1, "e\u0301": 2}
    definition = _spec(examples=values)
    escaped = json.dumps({"name": "pair", "spec_json": definition}).encode()
    literal = json.dumps(
        {"expected_revision": 1, "spec_json": definition}, ensure_ascii=False
    ).encode()
    assert escaped.count(rb"\ud83c\udf10") == 2 and literal.count(globe.encode()) == 2
    async with _workflow_http() as client:
        created = await client.post("/api/workflow-defs/", content=escaped)
        assert created.status_code == 201
        path = f"/api/workflow-defs/{created.json()['id']}"
        first = (await client.get(path)).json()
        assert first["spec_json"]["examples"] == values

        async def pieces():
            split = literal.index(globe.encode()) + 2
            yield literal[:split]
            yield literal[split:]

        result = await client.put(path, content=pieces())
        assert result.status_code == 200 and result.json()["revision"] == 1
        saved = (await client.get(path)).json()
        assert saved["content_hash"] == first["content_hash"]
        assert saved["revision_id"] == first["revision_id"]
        assert (await client.get(path, params={"revision": 2})).status_code == 404


async def test_workflow_names_are_scoped_to_one_object(patched_svc, monkeypatch):
    import json
    from unittest.mock import AsyncMock

    from lionagi_studio.services import workflow_run

    execute = AsyncMock(return_value={"ready": True})
    monkeypatch.setattr(workflow_run, "run_workflow_def", execute)
    raw = (
        rb'{"inputs":{"a":1,"A":2,"\u00e9":3,"e\u0301":4},'
        rb'"expected_profiles":{"left":{"a":0},"right":{"\u0061":false}}}'
    )
    decodes = []
    loads = json.loads

    def observe(data, *args, **kwargs):
        if data == raw or data == raw.decode():
            decodes.append(data)
        return loads(data, *args, **kwargs)

    async def pieces():
        yield raw[:11]
        yield raw[11:]

    monkeypatch.setattr(json, "loads", observe)
    async with _workflow_http() as client:
        response = await client.post("/api/workflow-defs/id/check-run", content=pieces())
    assert response.status_code == 200
    assert len(decodes) == 1
    execute.assert_awaited_once_with(
        "id",
        {"a": 1, "A": 2, "é": 3, "e\u0301": 4},
        base_dir=None,
        _check_only=True,
        _expected_spec=None,
        _expected_profiles={"left": {"a": 0}, "right": {"a": False}},
    )


@pytest.mark.parametrize(
    "raw", [b"", b'{"inputs":', b'{"inputs":"wrong type"}'], ids=["missing", "syntax", "type"]
)
async def test_workflow_request_keeps_body_validation(patched_svc, raw):
    async with _workflow_http() as client:
        response = await client.post("/api/workflow-defs/id/check-run", content=raw)
    assert response.status_code == 422
    error = response.json()["detail"][0]
    assert error["loc"][0] == "body" and error["msg"] != "Duplicate JSON name"


@pytest.mark.parametrize("size", [2_097_151, 2_097_152])
async def test_workflow_request_allows_the_full_body_budget(
    patched_svc, temp_db_path_without_url, size
):
    svc, _ = patched_svc
    body = b'{"name":"edge"}'

    async def chunks():
        yield body
        yield b" " * (size - len(body))

    async with _workflow_http() as client:
        response = await client.post(
            "/api/workflow-defs/", content=chunks(), headers={"Content-Encoding": "Identity"}
        )
    assert response.status_code == 201, response.text
    assert (await svc.get_workflow_def(response.json()["id"]))["revision"] == 1


@pytest.mark.parametrize(
    ("method", "path", "headers"),
    [
        ("POST", "", {}),
        ("PUT", "id", {"Content-Length": "1"}),
        ("POST", "id/check-run", {}),
        ("POST", "id/run", {"Content-Length": "2097152"}),
    ],
    ids=["create", "update", "check", "run"],
)
async def test_workflow_body_limit_precedes_json_store_and_execution(
    patched_svc, monkeypatch, method, path, headers
):
    from unittest.mock import AsyncMock, Mock

    from lionagi_studio.services import workflow_run

    svc, _ = patched_svc
    parse, store, run = AsyncMock(), Mock(), AsyncMock()
    monkeypatch.setattr(svc._WorkflowRequest, "json", parse)
    monkeypatch.setattr(svc, "StateDB", store)
    monkeypatch.setattr(workflow_run, "run_workflow_def", run)

    async def chunks():
        body = b'{"inputs":{"topic":"private"},"expected_spec":{},"expected_profiles":{}}'
        yield body
        yield b" " * (2_097_152 - len(body))
        yield b" "

    async with _workflow_http() as client:
        response = await client.request(
            method, "/api/workflow-defs/" + path, content=chunks(), headers=headers
        )
    assert response.status_code == 413
    assert response.json() == {"detail": "Workflow request exceeds 2097152 bytes"}
    parse.assert_not_awaited()
    store.assert_not_called()
    run.assert_not_awaited()


async def test_workflow_stops_reading_on_unsupported_encoding_or_first_excess_byte():
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from lionagi_studio.services.workflow_defs import _WorkflowRequest

    scope = {
        "type": "http",
        "headers": [(b"content-encoding", b"identity"), (b"content-encoding", b"gzip")],
    }
    receive = AsyncMock(side_effect=AssertionError("read an unsupported request"))
    with pytest.raises(HTTPException) as failure:
        await _WorkflowRequest(scope, receive).body()
    assert failure.value.status_code == 415
    assert "identity" in failure.value.detail
    receive.assert_not_awaited()

    events = [
        {"type": "http.request", "body": chunk, "more_body": True}
        for chunk in (b"x" * 2_097_152, b"x")
    ]
    receive = AsyncMock(side_effect=events)
    with pytest.raises(HTTPException) as failure:
        await _WorkflowRequest({"type": "http", "headers": []}, receive).body()
    assert failure.value.status_code == 413
    assert receive.await_count == 2


async def test_workflow_rejects_many_small_nodes_as_one_oversized_spec(
    patched_svc, temp_db_path_without_url
):
    import json

    svc, _ = patched_svc
    created = await svc.create_workflow_def({"name": "original"})
    def_id = created["id"]
    nodes = [
        {
            "id": f"n{i}",
            "kind": "chat",
            "pos": {"x": i, "y": 0},
            "config": {"prompt": "private" + "é" * 2700},
        }
        for i in range(200)
    ]
    body = json.dumps(
        {"name": "changed", "spec_json": _spec(nodes=nodes, edges=[])}, ensure_ascii=False
    ).encode()
    assert len(body) < 2_097_152
    async with _workflow_http() as client:
        for method, suffix in (("POST", ""), ("PUT", def_id)):
            result = await client.request(method, "/api/workflow-defs/" + suffix, content=body)
            assert result.status_code == 422
            assert result.json() == {"detail": "Workflow spec exceeds 1048576 UTF-8 bytes"}
    assert [d["name"] for d in await svc.list_workflow_defs()] == ["original"]
    assert await svc.get_workflow_def(def_id, revision=2) is None


async def test_two_http_editors_share_one_successor(patched_svc):
    import asyncio

    import httpx

    from lionagi_studio.app import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:8765",
        headers={"Content-Type": "application/json"},
    ) as client:
        forbidden = await client.post(
            "/api/workflow-defs/", json={"name": "forbidden", "namespace": "other"}
        )
        assert forbidden.status_code == 422
        created = await client.post(
            "/api/workflow-defs/", json={"name": "race", "spec_json": _spec()}
        )
        assert created.status_code == 201
        assert set(created.json()) == {"id", "name", "created_at"}
        path = f"/api/workflow-defs/{created.json()['id']}"
        responses = await asyncio.gather(
            *(
                client.put(
                    path, json={"expected_revision": 1, "spec_json": _spec(outputs=[output])}
                )
                for output in ("one", "two")
            )
        )
        assert sorted(response.status_code for response in responses) == [200, 409]
        assert next(r.json() for r in responses if r.status_code == 200) == {
            "ok": True,
            "revision": 2,
        }
        head = (await client.get(path)).json()
        stale = await client.put(
            path, json={"expected_revision": 1, "spec_json": head["spec_json"], "name": "stale"}
        )
        assert stale.status_code == 409
        ahead = await client.put(
            path, json={"expected_revision": 3, "spec_json": head["spec_json"]}
        )
        assert ahead.status_code == 409
        assert (await client.get(path)).json() == head
        assert (
            await client.put(path, json={"expected_revision": 2, "spec_json": head["spec_json"]})
        ).json() == {"ok": True, "revision": 2}
        initial = await client.get(path, params={"revision": 1})
        assert initial.status_code == 200
        assert initial.json()["spec_json"] == _spec()
        by_revision = (await client.get(path, params={"revision": 2})).json()
        assert by_revision["id"] == head["revision_id"]
        assert (
            await client.get(path, params={"content_hash": head["content_hash"]})
        ).json() == by_revision
        assert (await client.get(path, params={"revision": 3})).status_code == 404
        assert (await client.delete(path)).status_code == 200
        deleted = await client.get(path)
        assert deleted.status_code == 200
        deleted_head = deleted.json()
        assert deleted_head == {**head, "updated_at": deleted_head["updated_at"]}
        assert (await client.post(f"{path}/run", json={})).status_code == 404
        historical = await client.get(path, params={"revision": 1})
        assert historical.status_code == 200
        assert historical.json() == initial.json()
        assert (await client.get(path, params={"revision": 2})).json() == by_revision
        assert (
            await client.get(path, params={"content_hash": head["content_hash"]})
        ).json() == by_revision
