# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Leg-host inputs: the path grammar, the blob store, and placement in a leg's worktree."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import time
from collections import Counter
from pathlib import Path

import pytest

from lionhub.serve.daemon import leg_files, leg_host

from . import test_leg_host as _leg_host_tests
from .test_leg_host import HEAD, TOKEN, _client, _request

# The leg-host fixture, shared with the module that defines it.
host = _leg_host_tests.host

AUTH = {"Authorization": f"Bearer {TOKEN}"}
OCTET = {"Content-Type": "application/octet-stream"}
JSON = {"Content-Type": "application/json"}
BLOB = {**AUTH, **OCTET}
BLOB_CAP_ENV = "LIONAGI_STUDIO_LEG_HOST_MAX_BLOB_BYTES"
STORE_CAP_ENV = "LIONAGI_STUDIO_LEG_HOST_MAX_STORE_BYTES"
INV = "0123abcd4567"


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def _chunks(*parts: bytes):
    for part in parts:
        yield part


def _store(data: bytes, *, length: int | None = None, digest: str | None = None) -> bool:
    return asyncio.run(
        leg_files.store_blob(
            digest or _digest(data),
            _chunks(data),
            length=len(data) if length is None else length,
        )
    )


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty blob store under a fresh home, with the default caps and no pins."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(BLOB_CAP_ENV, raising=False)
    monkeypatch.delenv(STORE_CAP_ENV, raising=False)
    monkeypatch.setattr(leg_files, "_pinned", Counter())
    return home / ".lionagi" / "leg_blobs"


def _parsed(files: dict[str, bytes]) -> tuple[leg_files.LegInput, ...]:
    for data in files.values():
        _store(data)
    return leg_files.parse_inputs(
        [{"path": path, "sha256": _digest(data)} for path, data in files.items()]
    )


# ── The path grammar ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path", ["a.txt", "dir/sub/file-1_2.json", "x" * 255, "/".join(["d"] * 100), ".env.example"]
)
def test_a_plain_relative_path_is_a_leg_path(path: str) -> None:
    assert leg_files.validate_leg_path(path, field="p") == path


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/etc/passwd",
        "a//b",
        "a/",
        "./a",
        "a/./b",
        "a/../b",
        "..",
        "a b",
        "a\\b",
        "caf\u00e9",
        "x" * 256,
        "d/" * 512 + "f",
        7,
        None,
    ],
)
def test_a_path_that_is_not_plain_relative_and_bounded_is_refused(path: object) -> None:
    with pytest.raises(ValueError, match="p"):
        leg_files.validate_leg_path(path, field="p")


@pytest.mark.parametrize(
    "path",
    [
        ".git",
        ".git/config",
        "sub/.git/config",
        ".GIT/config",
        "vendor/.Git",
        "x/.Claude/settings.json",
        ".mcp.json",
        "a/.MCP.json",
        ".LioNagi/agents/x.md",
    ],
)
def test_a_reserved_name_is_refused_in_any_place_and_any_case(path: str) -> None:
    with pytest.raises(ValueError, match="may not carry"):
        leg_files.validate_leg_path(path, field="p")


def test_the_reserved_names_cover_the_configuration_a_leg_host_refuses_in_a_tree() -> None:
    assert {".git", *leg_host._TREE_CONFIG_NAMES} <= leg_files._RESERVED_NAMES


# ── Naming inputs in a launch ───────────────────────────────────────────────


def test_inputs_name_stored_blobs_by_path_and_digest(store: Path) -> None:
    parsed = _parsed({"in/a.txt": b"alpha", "b.txt": b"beta"})
    assert [(item.path, item.sha256, item.size) for item in parsed] == [
        ("in/a.txt", _digest(b"alpha"), 5),
        ("b.txt", _digest(b"beta"), 4),
    ]
    assert leg_files.parse_inputs(None) == () == leg_files.parse_inputs([])


def test_an_input_never_uploaded_is_refused(store: Path) -> None:
    with pytest.raises(ValueError, match="has not been uploaded"):
        leg_files.parse_inputs([{"path": "a.txt", "sha256": "0" * 64}])


@pytest.mark.parametrize(
    ("first", "second"),
    [("A.txt", "a.txt"), ("dir", "DIR/x"), ("Dir/x", "dir"), ("same", "same")],
)
def test_two_inputs_may_not_share_a_path_or_nest_in_any_case(
    store: Path, first: str, second: str
) -> None:
    _store(b"data")
    entries = [{"path": p, "sha256": _digest(b"data")} for p in (first, second)]
    with pytest.raises(ValueError, match="collides"):
        leg_files.parse_inputs(entries)


def test_inputs_that_are_not_well_formed_are_refused(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(b"five!")
    digest = _digest(b"five!")
    with pytest.raises(ValueError, match="must be a list"):
        leg_files.parse_inputs({"path": "a", "sha256": digest})
    with pytest.raises(ValueError, match="exactly"):
        leg_files.parse_inputs([{"path": "a", "sha256": digest, "mode": "rw"}])
    with pytest.raises(ValueError, match="SHA-256"):
        leg_files.parse_inputs([{"path": "a", "sha256": digest.upper()}])
    with pytest.raises(ValueError, match="may not carry"):
        leg_files.parse_inputs([{"path": "sub/.GIT/config", "sha256": digest}])
    many = [{"path": f"f{n}", "sha256": digest} for n in range(leg_files.MAX_INPUTS + 1)]
    with pytest.raises(ValueError, match=f"takes {leg_files.MAX_INPUTS}"):
        leg_files.parse_inputs(many)
    monkeypatch.setattr(leg_files, "MAX_TOTAL_INPUT_BYTES", 9)
    with pytest.raises(ValueError, match="more than 9 bytes"):
        leg_files.parse_inputs([{"path": p, "sha256": digest} for p in ("a", "b")])


# ── The blob store ──────────────────────────────────────────────────────────


def test_an_upload_is_stored_once_under_its_digest_and_kept_private(store: Path) -> None:
    data = b"payload"
    assert _store(data) is True
    path = store / _digest(data)
    assert path.read_bytes() == data
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    stale = time.time() - 30 * 24 * 3600
    os.utime(path, (stale, stale))
    # Uploaded again: kept as it is, and marked used now.
    assert _store(data) is False
    assert path.stat().st_mtime > stale + 3600
    assert sorted(p.name for p in store.iterdir()) == [_digest(data)]


@pytest.mark.parametrize(
    ("length", "digest_of", "names"),
    [
        (7, b"other", "hashes to"),
        (4, b"payload", "longer than"),
        (9, b"payload", "not its declared"),
    ],
)
def test_an_upload_that_differs_from_its_declaration_stores_nothing(
    store: Path, length: int, digest_of: bytes, names: str
) -> None:
    with pytest.raises(ValueError, match=names):
        _store(b"payload", length=length, digest=_digest(digest_of))
    # No blob under any name, and no temporary file left behind.
    assert list(store.iterdir()) == []


def test_an_upload_declared_over_the_blob_cap_is_refused_unread(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(BLOB_CAP_ENV, "8")
    read: list[int] = []

    async def body():
        read.append(9)
        yield b"x" * 9

    with pytest.raises(leg_files.BlobTooLargeError):
        asyncio.run(leg_files.store_blob(_digest(b"x" * 9), body(), length=9))
    assert read == []


def test_a_body_longer_than_it_declares_is_cut_off_where_it_runs_past(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap holds on the bytes as they arrive, not only on the header."""
    monkeypatch.setenv(BLOB_CAP_ENV, "8")
    sent: list[int] = []

    async def body():
        for _ in range(100):
            sent.append(4)
            yield b"y" * 4

    with pytest.raises(ValueError, match="longer than"):
        asyncio.run(leg_files.store_blob("0" * 64, body(), length=8))
    assert sum(sent) == 12
    assert list(store.iterdir()) == []


def test_an_upload_past_the_store_total_is_refused(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(b"a" * 10)
    monkeypatch.setenv(STORE_CAP_ENV, "15")
    with pytest.raises(leg_files.StoreFullError):
        _store(b"b" * 6)
    assert _store(b"c" * 5) is True


def test_a_cap_that_is_not_a_positive_integer_stops_a_leg_host_starting(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv(BLOB_CAP_ENV, "0")
    monkeypatch.setenv(STORE_CAP_ENV, "lots")
    reasons = leg_host.startup_refusals(host="127.0.0.1")
    assert any(BLOB_CAP_ENV in reason for reason in reasons)
    assert any(STORE_CAP_ENV in reason for reason in reasons)


def test_the_sweep_goes_by_last_use_and_spares_pinned_digests(store: Path) -> None:
    for data in (b"old", b"new", b"pinned"):
        _store(data)
    stale = time.time() - leg_files.BLOB_RETENTION_SECONDS - 60
    for data in (b"old", b"pinned"):
        os.utime(store / _digest(data), (stale, stale))
    part = store / f".{'a' * 64}.{'b' * 16}.part"
    part.write_bytes(b"half an upload")
    other = store / "notes.txt"
    other.write_text("not a blob")
    for path in (part, other):
        os.utime(path, (stale, stale))
    leg_files._pinned[_digest(b"pinned")] += 1

    removed = leg_files.sweep_blobs()

    assert sorted(removed) == sorted([_digest(b"old"), part.name])
    assert (store / _digest(b"new")).exists()
    assert (store / _digest(b"pinned")).exists()
    assert other.exists()
    leg_files.unpin_blobs([_digest(b"pinned")])
    assert leg_files.sweep_blobs() == [_digest(b"pinned")]


def test_pinning_marks_a_blob_used(store: Path) -> None:
    _store(b"in use")
    path = store / _digest(b"in use")
    stale = time.time() - leg_files.BLOB_RETENTION_SECONDS - 60
    os.utime(path, (stale, stale))
    leg_files.pin_blobs([_digest(b"in use")])
    leg_files.unpin_blobs([_digest(b"in use")])
    assert leg_files._pinned == Counter()
    assert leg_files.sweep_blobs() == []
    assert path.exists()


# ── Placement in a worktree ─────────────────────────────────────────────────


def test_inputs_are_placed_read_only_where_they_are_named(store: Path, tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    (tree / "src").mkdir(parents=True)
    inputs = _parsed({"in/deep/data.json": b"{}", "src/extra.txt": b"x"})

    leg_files.place_inputs(tree, inputs)

    placed = tree / "in" / "deep" / "data.json"
    assert placed.read_bytes() == b"{}"
    assert stat.S_IMODE(placed.stat().st_mode) == 0o444
    assert (tree / "src" / "extra.txt").read_bytes() == b"x"


def test_an_input_never_replaces_a_file_the_checkout_has(store: Path, tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "README.md").write_text("tracked")
    inputs = _parsed({"README.md": b"replaced"})

    with pytest.raises(leg_files.LegFileError, match="already has"):
        leg_files.place_inputs(tree, inputs)
    assert (tree / "README.md").read_text() == "tracked"


def test_a_symlinked_directory_in_the_checkout_cannot_carry_an_input_outside(
    store: Path, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept.txt").write_text("untouched")
    (tree / "docs").symlink_to(outside, target_is_directory=True)
    inputs = _parsed({"docs/planted.txt": b"planted", "docs/sub/deeper.txt": b"deeper"})

    with pytest.raises(leg_files.LegFileError, match="without following a link"):
        leg_files.place_inputs(tree, inputs)
    assert sorted(p.name for p in outside.iterdir()) == ["kept.txt"]
    assert (outside / "kept.txt").read_text() == "untouched"


def test_a_symlink_at_the_input_path_is_not_written_through(store: Path, tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    target = tmp_path / "outside.txt"
    (tree / "note.txt").symlink_to(target)
    inputs = _parsed({"note.txt": b"planted"})

    with pytest.raises(leg_files.LegFileError, match="already has"):
        leg_files.place_inputs(tree, inputs)
    assert not target.exists()


def test_a_blob_changed_in_the_store_is_not_placed(store: Path, tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    inputs = _parsed({"a.txt": b"original"})
    (store / inputs[0].sha256).write_bytes(b"tampered")

    with pytest.raises(leg_files.LegFileError, match="no longer hashes"):
        leg_files.place_inputs(tree, inputs)
    assert not (tree / "a.txt").exists()


# ── The routes ──────────────────────────────────────────────────────────────


@pytest.fixture
def leg_client(host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", TOKEN)
    monkeypatch.delenv(BLOB_CAP_ENV, raising=False)
    monkeypatch.delenv(STORE_CAP_ENV, raising=False)
    monkeypatch.setattr(leg_files, "_pinned", Counter())
    client = _client(monkeypatch, tmp_path)
    try:
        yield client
    finally:
        client.close()


def test_an_input_is_uploaded_once_and_reported_present(leg_client, host: Path) -> None:
    data = b"input bytes"
    digest = _digest(data)
    absent = leg_client.get(f"/api/leg-blobs/{digest}/stat", headers=AUTH)
    assert absent.json() == {"sha256": digest, "present": False, "size": None}

    first = leg_client.put(f"/api/leg-blobs/{digest}", content=data, headers=BLOB)
    assert first.status_code == 200, first.text
    assert first.json() == {"sha256": digest, "size": len(data), "stored": True}
    again = leg_client.put(f"/api/leg-blobs/{digest}", content=data, headers=BLOB)
    assert again.json()["stored"] is False
    present = leg_client.get(f"/api/leg-blobs/{digest}/stat", headers=AUTH)
    assert present.json() == {"sha256": digest, "present": True, "size": len(data)}
    assert (host / ".lionagi" / "leg_blobs" / digest).read_bytes() == data


def test_an_upload_must_declare_its_length_and_hash_to_its_name(leg_client) -> None:
    def chunked():
        yield b"chunked"

    unsized = leg_client.put(
        f"/api/leg-blobs/{_digest(b'chunked')}", content=chunked(), headers=BLOB
    )
    assert unsized.status_code == 411, unsized.text
    untyped = leg_client.put(
        f"/api/leg-blobs/{_digest(b'x')}", content=b"x", headers={**AUTH, **JSON}
    )
    assert untyped.status_code == 415, untyped.text
    misnamed = leg_client.put(f"/api/leg-blobs/{_digest(b'other')}", content=b"x", headers=BLOB)
    assert misnamed.status_code == 422
    assert "hashes to" in misnamed.json()["detail"]
    bad_digest = leg_client.get("/api/leg-blobs/abc/stat", headers=AUTH)
    assert bad_digest.status_code == 422


def test_an_upload_past_a_cap_is_refused_with_its_own_status(
    leg_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(BLOB_CAP_ENV, "4")
    big = leg_client.put(f"/api/leg-blobs/{_digest(b'12345')}", content=b"12345", headers=BLOB)
    assert big.status_code == 413, big.text
    monkeypatch.delenv(BLOB_CAP_ENV)
    monkeypatch.setenv(STORE_CAP_ENV, "4")
    full = leg_client.put(f"/api/leg-blobs/{_digest(b'12345')}", content=b"12345", headers=BLOB)
    assert full.status_code == 507, full.text


def test_an_upload_is_the_only_write_a_leg_host_adds(leg_client) -> None:
    digest = _digest(b"x")
    assert (
        leg_client.put(f"/api/leg-blobs/{digest}", content=b"x", headers=OCTET).status_code == 401
    )
    for method in ("POST", "DELETE", "PATCH"):
        refused = leg_client.request(method, f"/api/leg-blobs/{digest}", headers={**AUTH, **JSON})
        assert refused.status_code == 403, method
    upper = leg_client.put(
        f"/api/leg-blobs/{digest.upper()}", content=b"x", headers={**AUTH, **JSON}
    )
    assert upper.status_code == 403
    schedule = leg_client.post("/api/schedules/", json={}, headers=AUTH)
    assert schedule.status_code == 403
    assert "upload of their inputs" in schedule.json()["detail"]


def test_a_plain_daemon_stores_no_inputs_and_takes_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(leg_host.LEG_HOST_ENV, raising=False)
    monkeypatch.delenv("LIONAGI_STUDIO_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    client = _client(monkeypatch, tmp_path)
    digest = _digest(b"x")

    assert client.put(f"/api/leg-blobs/{digest}", content=b"x", headers=OCTET).status_code == 404
    assert client.get(f"/api/leg-blobs/{digest}/stat").status_code == 404
    launch = client.post(
        "/api/launches/",
        json={
            "action_kind": "agent",
            "action_agent": "reviewer",
            "action_prompt": "hi",
            "action_inputs": [{"path": "a.txt", "sha256": digest}],
        },
    )
    assert launch.status_code == 422 and "action_inputs" in launch.json()["detail"]
    assert not (tmp_path / "home" / ".lionagi" / "leg_blobs").exists()


# ── A launch with inputs ────────────────────────────────────────────────────


def _recording_launch(monkeypatch: pytest.MonkeyPatch, *, fail: bool = False) -> dict:
    import lionhub.serve.daemon.services.launches as svc

    recorded: dict = {}

    async def _record(argv, **kwargs):
        recorded.update(kwargs, argv=argv, pinned=dict(leg_files._pinned))
        if fail:
            raise RuntimeError("the launch could not be recorded")
        return INV

    async def _no_sweep(repo, *, live):
        return []

    monkeypatch.setattr(svc, "launch_detached_argv", _record)
    monkeypatch.setattr(leg_host, "sweep_worktrees", _no_sweep)
    return recorded


def test_a_launch_names_its_inputs_and_echoes_them(
    leg_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = _recording_launch(monkeypatch)
    digest = _digest(b"spec")
    assert leg_client.put(f"/api/leg-blobs/{digest}", content=b"spec", headers=BLOB).is_success
    refs = [{"path": "inputs/spec.md", "sha256": digest}]

    resp = leg_client.post("/api/launches/", json=_request(action_inputs=refs), headers=AUTH)

    assert resp.status_code == 202, resp.text
    assert resp.json()["action_inputs"] == refs
    assert recorded["node_metadata"] == {"repo": "lionagi", "head": HEAD, "inputs": refs}
    assert [(i.path, i.sha256) for i in recorded["leg"].inputs] == [("inputs/spec.md", digest)]
    # Held from the sweep while the launch is set up.
    assert recorded["pinned"] == {digest: 1}


def test_a_launch_that_fails_to_start_releases_its_pins(
    leg_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    _recording_launch(monkeypatch, fail=True)
    digest = _digest(b"spec")
    leg_client.put(f"/api/leg-blobs/{digest}", content=b"spec", headers=BLOB)
    refs = [{"path": "spec.md", "sha256": digest}]

    resp = leg_client.post("/api/launches/", json=_request(action_inputs=refs), headers=AUTH)

    assert resp.status_code == 500
    assert leg_files._pinned == Counter()


def test_a_launch_naming_a_missing_or_reserved_input_is_refused(
    leg_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = _recording_launch(monkeypatch)
    digest = _digest(b"spec")
    missing = leg_client.post(
        "/api/launches/",
        json=_request(action_inputs=[{"path": "spec.md", "sha256": digest}]),
        headers=AUTH,
    )
    assert missing.status_code == 422 and "has not been uploaded" in missing.json()["detail"]
    leg_client.put(f"/api/leg-blobs/{digest}", content=b"spec", headers=BLOB)
    reserved = leg_client.post(
        "/api/launches/",
        json=_request(action_inputs=[{"path": ".Claude/settings.json", "sha256": digest}]),
        headers=AUTH,
    )
    assert reserved.status_code == 422 and "may not carry" in reserved.json()["detail"]
    assert recorded == {}
    assert leg_files._pinned == Counter()


def _leg_with_inputs(files: dict[str, bytes]) -> leg_host.LegLaunch:
    for data in files.values():
        _store(data)
    inputs = leg_files.parse_inputs(
        [{"path": path, "sha256": _digest(data)} for path, data in files.items()]
    )
    return leg_host.LegLaunch(
        repo=leg_host.load_repos()["lionagi"], head=HEAD, agent="reviewer", inputs=inputs
    )


def _run_leg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tree: Path, leg: leg_host.LegLaunch
) -> tuple[dict, dict | None]:
    """Run one leg with a stand-in worktree and process; return what the process saw and the row."""
    import lionhub.orchestration.scheduler.subprocess as subprocess_mod
    import lionhub.serve.daemon.services.launches as svc
    import lionhub.state.db as state_db_mod
    from lionhub.state.db import StateDB

    monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", tmp_path / "state.db")
    seen: dict = {}

    async def _make(launch, inv_id):
        return tree

    async def _remove(repo, inv_id):
        return True

    async def _spawn(argv, inv_id, **kwargs):
        placed = Path(kwargs["cwd"]) / "in" / "spec.md"
        seen["bytes"] = placed.read_bytes()
        seen["mode"] = stat.S_IMODE(placed.stat().st_mode)
        return 0, ""

    monkeypatch.setattr(leg_host, "make_worktree", _make)
    monkeypatch.setattr(leg_host, "remove_worktree", _remove)
    monkeypatch.setattr(subprocess_mod, "spawn_and_wait", _spawn)

    async def _go():
        async with StateDB() as db:
            await db.create_invocation(
                {
                    "id": INV,
                    "skill": "launch:agent",
                    "plugin": "studio_launch",
                    "prompt": "review",
                    "started_at": time.time(),
                    "status": "running",
                    "node_metadata": None,
                }
            )
        await svc._spawn_detached(["li"], INV, tmp_path=None, action_kind="agent", leg=leg)
        async with StateDB() as db:
            return await db.get_invocation(INV)

    return seen, asyncio.run(_go())


def test_inputs_are_in_the_worktree_before_the_leg_starts(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leg_files, "_pinned", Counter())
    tree = tmp_path / "tree"
    tree.mkdir()
    leg = _leg_with_inputs({"in/spec.md": b"spec"})

    seen, row = _run_leg(tmp_path, monkeypatch, tree, leg)

    assert seen == {"bytes": b"spec", "mode": 0o444}
    assert row is not None and row["status"] == "completed"


def test_an_input_that_cannot_be_placed_fails_the_leg_before_it_starts(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(leg_files, "_pinned", Counter())
    tree = tmp_path / "tree"
    tree.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (tree / "in").symlink_to(outside, target_is_directory=True)
    leg = _leg_with_inputs({"in/spec.md": b"spec"})

    seen, row = _run_leg(tmp_path, monkeypatch, tree, leg)

    assert seen == {}
    assert row is not None and row["status"] == "failed"
    assert "without following a link" in row["status_reason_summary"]
    assert list(outside.iterdir()) == []
