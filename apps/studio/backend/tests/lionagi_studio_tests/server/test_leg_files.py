# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Leg-host inputs: the path grammar, the blob store, and placement in a leg's worktree."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import re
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
    """An empty blob store under a fresh home, with the default caps, no pins and no sweep yet."""
    home = tmp_path / "home"
    # The same home the leg-host fixture makes, when a test takes both.
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(BLOB_CAP_ENV, raising=False)
    monkeypatch.delenv(STORE_CAP_ENV, raising=False)
    _fresh_store_state(monkeypatch)
    return home / ".lionagi" / "leg_blobs"


def _fresh_store_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leg_files, "_in_flight", {})
    monkeypatch.setattr(leg_files, "_kept", {})
    monkeypatch.setattr(leg_files, "_last_sweep", None)


def _on_disk(store: Path) -> int:
    """Bytes of the blobs and temporary files in *store*, counted from a listing."""
    return sum(
        entry.lstat().st_size
        for entry in store.iterdir()
        if leg_files._DIGEST.fullmatch(entry.name) or leg_files._PART.fullmatch(entry.name)
    )


def _usage(store: Path) -> int:
    """The bytes a room check of *store* counts as held or promised."""
    with leg_files._store_lock:
        return leg_files._store_usage(store)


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
    assert {".git", *leg_host._TREE_CONFIG_NAMES} == leg_files._RESERVED_NAMES


def test_the_upload_route_and_the_store_require_the_same_digest() -> None:
    from lionhub.serve.daemon.app import _LEG_HOST_UPLOAD_PATH

    assert _LEG_HOST_UPLOAD_PATH.pattern == "/api/leg-blobs/" + leg_files._DIGEST.pattern
    assert _LEG_HOST_UPLOAD_PATH.flags == leg_files._DIGEST.flags


def test_the_remote_legs_guide_matches_the_path_grammar() -> None:
    guide = Path(__file__).resolve().parents[6] / "docs/guides/remote-legs.md"
    text = " ".join(guide.read_text(encoding="utf-8").split())
    part = re.search(r"Each part is (\d+) to (\d+) characters from `([^`]+)`", text)
    assert part is not None
    low, high, chars = part.groups()
    assert leg_files._COMPONENT.pattern == f"[{chars.replace(' ', '')}]{{{low},{high}}}"
    assert f"The whole path is at most {leg_files._MAX_PATH_CHARS} characters." in text
    reserved = re.search(r"No part is (.+?), compared without regard to case\.", text)
    assert reserved is not None
    assert set(re.findall(r"`([^`]+)`", reserved[1])) == leg_files._RESERVED_NAMES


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
    out_part = store / f".out.{'c' * 16}.part"
    out_part.write_bytes(b"half an output")
    os.utime(out_part, (stale, stale))
    pins = leg_files.pin_blobs([_digest(b"pinned")])
    os.utime(store / _digest(b"pinned"), (stale, stale))

    removed = leg_files.sweep_blobs()

    assert sorted(removed) == sorted([_digest(b"old"), part.name, out_part.name])
    assert (store / _digest(b"new")).exists()
    assert (store / _digest(b"pinned")).exists()
    assert other.exists()
    pins.release()
    assert leg_files.sweep_blobs() == [_digest(b"pinned")]


def test_pinning_marks_a_blob_used(store: Path) -> None:
    _store(b"in use")
    path = store / _digest(b"in use")
    stale = time.time() - leg_files.BLOB_RETENTION_SECONDS - 60
    os.utime(path, (stale, stale))
    leg_files.pin_blobs([_digest(b"in use")]).release()
    assert leg_files.BlobPins._snapshot() == Counter()
    assert leg_files.sweep_blobs() == []
    assert path.exists()


def test_changing_a_pin_snapshot_cannot_unpin_a_running_leg(store: Path) -> None:
    digest = _digest(b"live")
    _store(b"live")
    first = leg_files.pin_blobs([digest])
    second = leg_files.pin_blobs([digest])
    try:
        snapshot = leg_files.BlobPins._snapshot()
        assert snapshot == {digest: 2}
        snapshot.clear()
        first.release()
        first.release()
        assert leg_files.BlobPins._snapshot() == {digest: 1}
        later = time.time() + leg_files.BLOB_RETENTION_SECONDS + 60
        assert leg_files.sweep_blobs(now=later) == []
    finally:
        first.release()
        second.release()
    assert leg_files.sweep_blobs(now=later) == [digest]


def test_pins_are_released_once_however_often_release_is_called(store: Path) -> None:
    digest = _digest(b"shared")
    _store(b"shared")
    other_launch = leg_files.pin_blobs([digest])
    this_launch = leg_files.pin_blobs([digest])

    this_launch.release()
    this_launch.release()

    assert leg_files.BlobPins._snapshot() == Counter({digest: 1})
    other_launch.release()
    assert leg_files.BlobPins._snapshot() == Counter()


def test_uploads_in_flight_count_at_their_declared_length(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two uploads that each fit but together do not: the second is refused while the first
    has sent one byte of six."""
    monkeypatch.setenv(STORE_CAP_ENV, "10")
    first, second = b"123456", b"abcdef"

    async def _go() -> None:
        gate = asyncio.Event()

        async def _slow():
            yield first[:1]
            await gate.wait()
            yield first[1:]

        upload = asyncio.create_task(leg_files.store_blob(_digest(first), _slow(), length=6))
        for _ in range(100):
            if leg_files._in_flight:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        with pytest.raises(leg_files.StoreFullError):
            await leg_files.store_blob(_digest(second), _chunks(second), length=6)
        gate.set()
        assert await upload is True

    asyncio.run(_go())
    assert leg_files._in_flight == {}
    assert sorted(p.name for p in store.iterdir()) == [_digest(first)]


def test_a_failed_upload_gives_back_what_it_held(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(STORE_CAP_ENV, "10")
    with pytest.raises(ValueError, match="hashes to"):
        _store(b"123456", digest=_digest(b"other"))
    assert leg_files._in_flight == {}
    assert _store(b"abcdefgh") is True


def test_an_upload_whose_digest_is_stored_meanwhile_keeps_the_stored_blob(store: Path) -> None:
    """Two uploads of one body at once: the first to finish keeps it, the other reports it kept."""
    data = b"same body"
    digest = _digest(data)

    async def _go() -> tuple[bool, bool]:
        gate = asyncio.Event()

        async def _slow():
            yield data[:1]
            await gate.wait()
            yield data[1:]

        slow = asyncio.create_task(leg_files.store_blob(digest, _slow(), length=len(data)))
        for _ in range(100):
            if leg_files._in_flight:
                break
            await asyncio.sleep(0.01)
        fast = await leg_files.store_blob(digest, _chunks(data), length=len(data))
        kept = store / digest
        stale = time.time() - 3600
        os.utime(kept, (stale, stale))
        inode = kept.stat().st_ino
        gate.set()
        late = await slow
        assert kept.stat().st_ino == inode
        assert kept.stat().st_mtime > stale
        return fast, late

    assert asyncio.run(_go()) == (True, False)
    assert leg_files._in_flight == {}
    assert sorted(p.name for p in store.iterdir()) == [digest]
    assert (store / digest).read_bytes() == data
    # Kept once, so counted once.
    assert _usage(store) == _on_disk(store) == len(data)


def test_a_kept_file_is_closed_before_it_takes_its_digest_name(
    store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uploads and outputs alike: no handle is still writing the file when it is renamed."""
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "out.md").write_bytes(b"an output")
    renamed = os.replace
    open_at_rename: list[bool] = []

    def _replace(src, dst) -> None:
        part = os.stat(src)
        held = False
        for name in os.listdir("/dev/fd"):
            try:
                st = os.fstat(int(name))
            except OSError:
                continue
            held = held or (st.st_ino, st.st_dev) == (part.st_ino, part.st_dev)
        open_at_rename.append(held)
        renamed(src, dst)

    monkeypatch.setattr(leg_files.os, "replace", _replace)
    assert _store(b"an upload") is True
    kept = leg_files.collect_outputs(tree, ["out.md"], group_gone=True)

    assert kept == [{"path": "out.md", "sha256": _digest(b"an output"), "size": 9}]
    assert open_at_rename == [False, False]


def test_the_room_check_lists_the_store_only_the_first_time(
    store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uploads and kept outputs check for room against a running total, not a listing."""
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "out.md").write_bytes(b"an output")
    listed: list[Path] = []
    iterdir = Path.iterdir

    def _iterdir(self: Path):
        if self == store:
            listed.append(self)
        return iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _iterdir)
    for data in (b"one", b"two", b"three"):
        assert _store(data) is True
    kept = leg_files.collect_outputs(tree, ["out.md"], group_gone=True)

    assert kept == [{"path": "out.md", "sha256": _digest(b"an output"), "size": 9}]
    assert len(listed) == 1
    assert _usage(store) == _on_disk(store) == 3 + 3 + 5 + 9


def test_the_running_total_follows_each_write_and_sweep(store: Path, tmp_path: Path) -> None:
    """After a new blob, the same blob again, a refused upload, kept outputs and a sweep, the
    total a room check reads is what the store holds."""
    tree = tmp_path / "tree"
    tree.mkdir()
    _store(b"first")
    assert _usage(store) == _on_disk(store) == 5

    assert _store(b"first") is False
    with pytest.raises(ValueError, match="hashes to"):
        _store(b"refused", digest=_digest(b"other"))
    assert _usage(store) == _on_disk(store) == 5

    (tree / "same.md").write_bytes(b"first")
    (tree / "new.md").write_bytes(b"an output")
    kept = leg_files.collect_outputs(tree, ["same.md", "new.md"], group_gone=True)
    assert [entry["size"] for entry in kept] == [5, 9]
    assert _usage(store) == _on_disk(store) == 14

    stale = time.time() - leg_files.BLOB_RETENTION_SECONDS - 60
    os.utime(store / _digest(b"first"), (stale, stale))
    assert leg_files.sweep_blobs() == [_digest(b"first")]
    assert _usage(store) == _on_disk(store) == 9


def test_a_sweep_counts_what_another_process_changed_in_the_store(store: Path) -> None:
    """Between sweeps the total moves only with this process's own writes; a sweep counts the
    store again, so files added or removed by anything else count from then on."""
    _store(b"kept")
    left = store / f".{'a' * 64}.{'b' * 16}.part"
    left.write_bytes(b"left by a crash")
    (store / _digest(b"kept")).unlink()
    assert _usage(store) == 4

    assert leg_files.sweep_blobs() == []
    assert _usage(store) == _on_disk(store) == len(b"left by a crash")


def test_a_store_removed_whole_is_counted_afresh(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(b"kept")
    for entry in store.iterdir():
        entry.unlink()
    store.rmdir()
    assert leg_files.sweep_blobs() == []

    monkeypatch.setenv(STORE_CAP_ENV, "5")
    assert _store(b"fresh") is True
    assert _usage(store) == _on_disk(store) == 5


def test_the_sweep_leaves_an_upload_that_is_still_arriving(store: Path) -> None:
    """However old its temporary file looks, a write this process is filling is not removed."""
    data = b"slow body"

    async def _go() -> bool:
        gate = asyncio.Event()

        async def _slow():
            yield data[:1]
            await gate.wait()
            yield data[1:]

        upload = asyncio.create_task(leg_files.store_blob(_digest(data), _slow(), length=len(data)))
        for _ in range(100):
            if leg_files._in_flight:
                break
            await asyncio.sleep(0.01)
        (part,) = [entry for entry in store.iterdir() if entry.name in leg_files._in_flight]
        stale = time.time() - 2 * 24 * 3600
        os.utime(part, (stale, stale))
        assert leg_files.sweep_blobs() == []
        assert part.exists()
        gate.set()
        return await upload

    assert asyncio.run(_go()) is True
    assert _usage(store) == _on_disk(store) == len(data)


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
    _fresh_store_state(monkeypatch)
    client = _client(monkeypatch, tmp_path)
    try:
        yield client
    finally:
        client.close()


def _hold_chunk_write(monkeypatch: pytest.MonkeyPatch):
    import threading

    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    release = threading.Event()
    write = leg_files._PartWriter.write

    def held_write(part, chunk):
        loop.call_soon_threadsafe(started.set)
        # Fail before waiting if the loop itself would have to release this write.
        assert threading.get_ident() != loop_thread, "chunk write on the event loop"
        assert release.wait(10), "chunk write never released"
        write(part, chunk)

    monkeypatch.setattr(leg_files._PartWriter, "write", held_write)
    return started, release


def test_a_stat_answers_while_an_upload_is_writing_a_chunk(
    leg_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    data = b"upload"
    url = f"/api/leg-blobs/{_digest(data)}"

    async def _go() -> None:
        started, release = _hold_chunk_write(monkeypatch)
        transport = httpx.ASGITransport(app=leg_client.app)
        async with httpx.AsyncClient(transport=transport, base_url=leg_client.base_url) as client:
            upload = asyncio.create_task(client.put(url, content=data, headers=BLOB))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                response = await client.get(f"{url}/stat", headers=AUTH)
                assert response.status_code == 200, response.text
                assert response.json()["present"] is False
                assert not upload.done()
            finally:
                release.set()
                stored = await upload
            assert stored.status_code == 200, stored.text
            assert stored.json()["stored"] is True

    asyncio.run(_go())


def test_cancelled_upload_keeps_its_file_and_reservation_until_the_write_finishes(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"cancelled"

    async def _go() -> None:
        started, release = _hold_chunk_write(monkeypatch)
        upload = asyncio.create_task(
            leg_files.store_blob(_digest(data), _chunks(data), length=len(data))
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            if upload.done():
                await upload
            assert upload.cancel()
            await asyncio.sleep(0)
            assert not upload.done()
            assert _usage(store) == len(data)
            assert [p.name for p in store.iterdir()] == list(leg_files._in_flight)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await upload

    asyncio.run(_go())
    assert leg_files._in_flight == {}
    assert _usage(store) == 0
    assert list(store.iterdir()) == []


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
        recorded.update(kwargs, argv=argv, pinned=leg_files.BlobPins._snapshot())
        if fail:
            raise RuntimeError("the launch could not be recorded")
        # A successful fake launch ends here, with no real task to release its pins.
        kwargs["pins"].release()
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


def _counted_sweeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record each sweep of the blob store, which lists the whole store."""
    sweeps: list[float] = []
    sweep = leg_files.sweep_blobs

    def _sweep(**kwargs) -> list[str]:
        sweeps.append(time.monotonic())
        return sweep(**kwargs)

    monkeypatch.setattr(leg_files, "sweep_blobs", _sweep)
    return sweeps


def _interval_passes() -> None:
    """Move the last sweep back one interval, as if that much time had passed since."""
    assert leg_files._last_sweep is not None
    leg_files._last_sweep -= leg_files.SWEEP_INTERVAL_SECONDS


def _upload(leg_client, data: bytes) -> None:
    resp = leg_client.put(f"/api/leg-blobs/{_digest(data)}", content=data, headers=BLOB)
    assert resp.status_code == 200, resp.text


def test_uploads_sweep_the_store_at_most_once_an_interval(
    leg_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    sweeps = _counted_sweeps(monkeypatch)
    _upload(leg_client, b"one")
    _upload(leg_client, b"two")
    assert len(sweeps) == 1

    _interval_passes()
    _upload(leg_client, b"three")
    assert len(sweeps) == 2


def test_a_launch_and_an_upload_share_one_sweep_interval(
    leg_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    _recording_launch(monkeypatch)
    sweeps = _counted_sweeps(monkeypatch)
    digest = _digest(b"spec")
    refs = [{"path": "inputs/spec.md", "sha256": digest}]

    def _launch() -> None:
        resp = leg_client.post("/api/launches/", json=_request(action_inputs=refs), headers=AUTH)
        assert resp.status_code == 202, resp.text

    _upload(leg_client, b"spec")
    _launch()
    assert len(sweeps) == 1

    _interval_passes()
    _launch()
    _upload(leg_client, b"more")
    assert len(sweeps) == 2


def test_a_launch_failing_after_its_task_holds_the_pins_releases_them_once(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """launch() releases its pins on a raise, and the task it started releases them when it
    ends. A raise after the task has taken them runs both; another launch's pin on the same
    digest must survive."""
    import lionhub.serve.daemon.services.launches as svc
    import lionhub.state.db as state_db_mod

    monkeypatch.setattr(leg_files, "_in_flight", {})
    monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(svc, "_launch_semaphore", None)
    _store(b"spec")
    digest = _digest(b"spec")
    other_launch = leg_files.pin_blobs([digest])

    class _RefusingSet(set):
        def add(self, item):
            raise RuntimeError("the task could not be kept")

    async def _ended(*args, **kwargs) -> None:
        return None

    async def _no_sweep(repo, *, live):
        return []

    monkeypatch.setattr(svc, "_detached_tasks", _RefusingSet())
    monkeypatch.setattr(svc, "_spawn_detached", _ended)
    monkeypatch.setattr(leg_host, "sweep_worktrees", _no_sweep)

    async def _go() -> None:
        with pytest.raises(RuntimeError, match="could not be kept"):
            await svc.launch(_request(action_inputs=[{"path": "spec.md", "sha256": digest}]))
        # The task runs to its end, and its done callbacks with it.
        for _ in range(5):
            await asyncio.sleep(0)

    asyncio.run(_go())
    assert leg_files.BlobPins._snapshot() == Counter({digest: 1})
    other_launch.release()
    assert leg_files.BlobPins._snapshot() == Counter()


def test_a_launch_that_fails_to_start_releases_its_pins(
    leg_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    _recording_launch(monkeypatch, fail=True)
    digest = _digest(b"spec")
    leg_client.put(f"/api/leg-blobs/{digest}", content=b"spec", headers=BLOB)
    refs = [{"path": "spec.md", "sha256": digest}]

    resp = leg_client.post("/api/launches/", json=_request(action_inputs=refs), headers=AUTH)

    assert resp.status_code == 500
    assert leg_files.BlobPins._snapshot() == Counter()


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
    assert leg_files.BlobPins._snapshot() == Counter()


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
    tree = tmp_path / "tree"
    tree.mkdir()
    leg = _leg_with_inputs({"in/spec.md": b"spec"})

    seen, row = _run_leg(tmp_path, monkeypatch, tree, leg)

    assert seen == {"bytes": b"spec", "mode": 0o444}
    assert row is not None and row["status"] == "completed"


def test_an_input_that_cannot_be_placed_fails_the_leg_before_it_starts(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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


# ── Outputs: the grammar ────────────────────────────────────────────────────


def test_outputs_are_leg_paths_named_once() -> None:
    assert leg_files.parse_outputs(None) == ()
    assert leg_files.parse_outputs(["out/report.md", "notes.txt"]) == ("out/report.md", "notes.txt")


@pytest.mark.parametrize(
    ("raw", "says"),
    [
        ("out.md", "must be a list"),
        ([".git"], "may not carry"),
        ([".GIT/config"], "may not carry"),
        (["../escape"], "each part"),
        (["/etc/passwd"], "each part"),
        (["Out.md", "out.md"], "collides"),
        (["out", "out/report.md"], "collides"),
        ([f"f{i}" for i in range(leg_files.MAX_OUTPUTS + 1)], "a launch takes"),
    ],
)
def test_an_output_list_that_is_not_plain_distinct_paths_is_refused(raw: object, says: str) -> None:
    with pytest.raises(ValueError, match=says):
        leg_files.parse_outputs(raw)


# ── Outputs: collection ─────────────────────────────────────────────────────


def _tree(tmp_path: Path, files: dict[str, bytes]) -> Path:
    tree = tmp_path / "tree"
    tree.mkdir(exist_ok=True)
    for name, data in files.items():
        path = tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return tree


def test_an_output_is_kept_as_a_blob_by_its_digest(store: Path, tmp_path: Path) -> None:
    tree = _tree(tmp_path, {"out/report.md": b"findings", "copy.md": b"findings"})

    kept = leg_files.collect_outputs(tree, ["out/report.md", "copy.md", "none.md"], group_gone=True)

    digest = _digest(b"findings")
    assert kept == [
        {"path": "out/report.md", "sha256": digest, "size": 8},
        {"path": "copy.md", "sha256": digest, "size": 8},
        {"path": "none.md", "error": "absent"},
    ]
    assert (store / digest).read_bytes() == b"findings"
    assert stat.S_IMODE((store / digest).stat().st_mode) == 0o600
    assert sorted(p.name for p in store.iterdir()) == [digest]
    assert leg_files._in_flight == {}


def test_nothing_is_read_while_the_legs_processes_may_live(store: Path, tmp_path: Path) -> None:
    tree = _tree(tmp_path, {"out.md": b"half written"})
    kept = leg_files.collect_outputs(tree, ["out.md"], group_gone=False)
    assert kept == [{"path": "out.md", "error": "still_running"}]
    assert not store.exists() or list(store.iterdir()) == []


def test_a_link_at_or_on_the_way_to_an_output_is_not_followed(store: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"host file")
    tree = _tree(tmp_path, {})
    (tree / "linked.txt").symlink_to(outside / "secret.txt")
    (tree / "dir").symlink_to(outside, target_is_directory=True)
    (tree / "plain").write_bytes(b"a file, not a directory")

    kept = leg_files.collect_outputs(
        tree, ["linked.txt", "dir/secret.txt", "plain/below.txt"], group_gone=True
    )

    assert kept == [
        {"path": "linked.txt", "error": "symlink"},
        {"path": "dir/secret.txt", "error": "symlink"},
        {"path": "plain/below.txt", "error": "absent"},
    ]
    assert not store.exists() or list(store.iterdir()) == []


def test_an_output_that_is_not_a_regular_file_is_refused(store: Path, tmp_path: Path) -> None:
    tree = _tree(tmp_path, {})
    (tree / "adir").mkdir()
    os.mkfifo(tree / "pipe")

    kept = leg_files.collect_outputs(tree, ["adir", "pipe"], group_gone=True)

    assert kept == [
        {"path": "adir", "error": "not_regular"},
        {"path": "pipe", "error": "not_regular"},
    ]


def test_a_hard_linked_output_is_refused(store: Path, tmp_path: Path) -> None:
    """A second name may be outside the worktree, where the leg could not read the file."""
    outside = tmp_path / "host-only.txt"
    outside.write_bytes(b"host file")
    tree = _tree(tmp_path, {"own.txt": b"the leg's own"})
    os.link(outside, tree / "linked.txt")

    kept = leg_files.collect_outputs(tree, ["linked.txt", "own.txt"], group_gone=True)

    assert kept == [
        {"path": "linked.txt", "error": "hard_linked"},
        {"path": "own.txt", "sha256": _digest(b"the leg's own"), "size": 13},
    ]
    assert sorted(p.name for p in store.iterdir()) == [_digest(b"the leg's own")]


def test_an_output_on_another_device_is_refused(store: Path, tmp_path: Path) -> None:
    tree = _tree(tmp_path, {"out.md": b"x"})
    fd = os.open(tree / "out.md", os.O_RDONLY)
    try:
        with pytest.raises(leg_files._OutputRefusedError) as refused:
            leg_files._store_output(fd, os.fstat(fd).st_dev + 1, 1024)
    finally:
        os.close(fd)
    assert refused.value.error == "other_device"


def test_outputs_past_a_size_limit_are_refused_one_by_one(
    store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = _tree(tmp_path, {"a.txt": b"123", "b.txt": b"456", "big.txt": b"12345", "c.txt": b"7"})
    monkeypatch.setenv(BLOB_CAP_ENV, "4")
    monkeypatch.setattr(leg_files, "MAX_TOTAL_OUTPUT_BYTES", 5)

    kept = leg_files.collect_outputs(tree, ["big.txt", "a.txt", "b.txt", "c.txt"], group_gone=True)

    assert [entry.get("error") for entry in kept] == ["too_large", None, "too_large", None]
    assert sorted(p.name for p in store.iterdir()) == sorted([_digest(b"123"), _digest(b"7")])


def test_an_output_the_store_has_no_room_for_is_refused(
    store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(b"1234")
    tree = _tree(tmp_path, {"out.md": b"56789"})
    monkeypatch.setenv(STORE_CAP_ENV, "8")

    kept = leg_files.collect_outputs(tree, ["out.md"], group_gone=True)

    assert kept == [{"path": "out.md", "error": "store_full"}]
    assert sorted(p.name for p in store.iterdir()) == [_digest(b"1234")]


def test_an_output_that_changes_while_copied_is_refused(
    store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = _tree(tmp_path, {"out.md": b"before"})
    real_read = os.read

    def _read_then_grow(fd: int, n: int) -> bytes:
        data = real_read(fd, n)
        with open(tree / "out.md", "ab") as grow:
            grow.write(b" and after")
        return data

    with monkeypatch.context() as patch:
        patch.setattr(leg_files.os, "read", _read_then_grow)
        kept = leg_files.collect_outputs(tree, ["out.md"], group_gone=True)

    assert kept == [{"path": "out.md", "error": "changed"}]
    assert list(store.iterdir()) == []


# ── Outputs: a launch and a leg ─────────────────────────────────────────────


def test_a_launch_names_its_outputs_and_echoes_them(
    leg_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = _recording_launch(monkeypatch)

    resp = leg_client.post(
        "/api/launches/", json=_request(action_outputs=["out/report.md"]), headers=AUTH
    )

    assert resp.status_code == 202, resp.text
    assert resp.json()["action_outputs"] == ["out/report.md"]
    assert recorded["leg"].outputs == ("out/report.md",)
    assert recorded["node_metadata"] == {
        "repo": "lionagi",
        "head": HEAD,
        "outputs": ["out/report.md"],
    }


def test_a_launch_naming_a_reserved_output_is_refused(
    leg_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = _recording_launch(monkeypatch)
    for path in (".git", ".GIT/config"):
        resp = leg_client.post("/api/launches/", json=_request(action_outputs=[path]), headers=AUTH)
        assert resp.status_code == 422 and "may not carry" in resp.json()["detail"], path
    assert recorded == {}


def _run_output_leg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outputs: tuple[str, ...],
    *,
    leaves: dict[str, bytes],
    gone: bool = True,
    setup_fails: bool = False,
    cancelled: bool = False,
) -> tuple[dict | None, dict | None, Path]:
    """Run one leg naming *outputs* whose process leaves *leaves* in its worktree.

    Returns the leg's stored record as the worktree was being removed, its invocation row,
    and the worktree.
    """
    import lionhub.orchestration.scheduler.subprocess as subprocess_mod
    import lionhub.serve.daemon.services.launches as svc
    import lionhub.state.db as state_db_mod
    from lionhub.state.db import StateDB

    monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", tmp_path / "state.db")
    tree = tmp_path / "tree"
    tree.mkdir()
    at_removal: dict = {}

    async def _make(launch, inv_id):
        if setup_fails:
            raise leg_host.LegSetupError("cannot fetch the head")
        return tree

    async def _remove(repo, inv_id):
        at_removal["record"] = leg_host.read_result(inv_id)
        return True

    async def _spawn(argv, inv_id, **kwargs):
        end = kwargs["group_end"]
        end.spawned = True
        for name, data in leaves.items():
            (Path(kwargs["cwd"]) / name).write_bytes(data)
        end.gone = gone
        if cancelled:
            raise asyncio.CancelledError
        return 0, ""

    monkeypatch.setattr(leg_host, "make_worktree", _make)
    monkeypatch.setattr(leg_host, "remove_worktree", _remove)
    monkeypatch.setattr(subprocess_mod, "spawn_and_wait", _spawn)
    leg = leg_host.LegLaunch(
        repo=leg_host.load_repos()["lionagi"], head=HEAD, agent="reviewer", outputs=outputs
    )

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
        try:
            await svc._spawn_detached(["li"], INV, tmp_path=None, action_kind="agent", leg=leg)
        except asyncio.CancelledError:
            pass
        async with StateDB() as db:
            return await db.get_invocation(INV)

    row = asyncio.run(_go())
    return at_removal.get("record"), row, tree


def test_a_legs_outputs_are_kept_before_its_worktree_goes(
    host: Path, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, row, _tree_path = _run_output_leg(
        tmp_path, monkeypatch, ("report.md", "missing.md"), leaves={"report.md": b"done"}
    )

    digest = _digest(b"done")
    assert record == {
        "result": None,
        "truncated": False,
        "outputs": [
            {"path": "report.md", "sha256": digest, "size": 4},
            {"path": "missing.md", "error": "absent"},
        ],
    }
    assert (store / digest).read_bytes() == b"done"
    assert row is not None and row["status"] == "completed"


def test_a_legs_outputs_are_not_read_unless_its_group_is_gone(
    host: Path, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, _row, _tree_path = _run_output_leg(
        tmp_path, monkeypatch, ("report.md",), leaves={"report.md": b"done"}, gone=False
    )
    assert record is not None
    assert record["outputs"] == [{"path": "report.md", "error": "still_running"}]
    assert not store.exists() or list(store.iterdir()) == []


def test_a_cancelled_legs_outputs_are_still_kept(
    host: Path, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, row, _tree_path = _run_output_leg(
        tmp_path, monkeypatch, ("report.md",), leaves={"report.md": b"partial"}, cancelled=True
    )
    assert record is not None
    assert record["outputs"] == [{"path": "report.md", "sha256": _digest(b"partial"), "size": 7}]
    assert row is not None and row["status"] == "cancelled"


def test_a_cancelled_legs_outputs_are_recorded_before_its_row_reads_cancelled(
    host: Path, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller that reads the terminal status at once finds the outputs' record beside it."""
    from lionhub.state.db import StateDB

    status_at_record: list[str | None] = []
    write_outputs = leg_host.write_outputs

    def _write(inv_id: str, outputs: list) -> None:
        async def _status() -> str | None:
            async with StateDB() as db:
                return ((await db.get_invocation(inv_id)) or {}).get("status")

        status_at_record.append(asyncio.run(_status()))
        write_outputs(inv_id, outputs)

    monkeypatch.setattr(leg_host, "write_outputs", _write)
    _record, row, _tree_path = _run_output_leg(
        tmp_path, monkeypatch, ("report.md",), leaves={"report.md": b"partial"}, cancelled=True
    )
    assert status_at_record == ["running"]
    assert row is not None and row["status"] == "cancelled"


def test_a_cancel_during_a_finished_legs_collection_still_ends_it(
    host: Path, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel landing while a finished leg's outputs are read waits for them, then ends the leg.

    The worktree is removed only after the outputs are recorded, the row is written with the
    status the leg earned, and the cancel is raised after that.
    """
    import threading

    import lionhub.orchestration.scheduler.subprocess as subprocess_mod
    import lionhub.serve.daemon.services.launches as svc
    import lionhub.state.db as state_db_mod
    from lionhub.state.db import StateDB

    monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", tmp_path / "state.db")
    tree = tmp_path / "tree"
    tree.mkdir()
    collecting = threading.Event()
    release = threading.Event()
    at_removal: list[dict | None] = []
    collect_outputs = leg_files.collect_outputs

    def _slow_collect(*args, **kwargs):
        collecting.set()
        release.wait(10)
        return collect_outputs(*args, **kwargs)

    async def _make(launch, inv_id):
        return tree

    async def _remove(repo, inv_id):
        at_removal.append(leg_host.read_result(inv_id))
        return True

    async def _spawn(argv, inv_id, **kwargs):
        end = kwargs["group_end"]
        end.spawned = True
        (Path(kwargs["cwd"]) / "report.md").write_bytes(b"done")
        end.gone = True
        return 0, ""

    monkeypatch.setattr(leg_files, "collect_outputs", _slow_collect)
    monkeypatch.setattr(leg_host, "make_worktree", _make)
    monkeypatch.setattr(leg_host, "remove_worktree", _remove)
    monkeypatch.setattr(subprocess_mod, "spawn_and_wait", _spawn)
    leg = leg_host.LegLaunch(
        repo=leg_host.load_repos()["lionagi"], head=HEAD, agent="reviewer", outputs=("report.md",)
    )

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
        task = asyncio.ensure_future(
            svc._spawn_detached(["li"], INV, tmp_path=None, action_kind="agent", leg=leg)
        )
        assert await asyncio.to_thread(collecting.wait, 10)
        svc._user_cancelled.add(INV)
        task.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with StateDB() as db:
            return await db.get_invocation(INV)

    row = asyncio.run(_go())
    assert at_removal == [
        {
            "result": None,
            "truncated": False,
            "outputs": [{"path": "report.md", "sha256": _digest(b"done"), "size": 4}],
        }
    ]
    assert row is not None and row["status"] == "completed"
    assert INV not in svc._user_cancelled


def test_a_leg_that_never_started_reports_its_outputs_not_run(
    host: Path, store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, row, _tree_path = _run_output_leg(
        tmp_path, monkeypatch, ("report.md",), leaves={}, setup_fails=True
    )
    assert record is not None
    assert record["outputs"] == [{"path": "report.md", "error": "not_run"}]
    assert row is not None and row["status"] == "failed"


# ── Outputs: reading them back ──────────────────────────────────────────────


def test_a_kept_output_is_read_back_by_its_digest(leg_client, host: Path, tmp_path: Path) -> None:
    from lionhub.state.db import StateDB

    tree = _tree(tmp_path, {"report.md": b"findings"})
    kept = leg_files.collect_outputs(tree, ["report.md"], group_gone=True)
    leg_host.write_outputs(INV, kept)

    async def _row() -> None:
        async with StateDB() as db:
            await db.create_invocation(
                {
                    "id": INV,
                    "skill": "launch:agent",
                    "plugin": "studio_launch",
                    "prompt": "review",
                    "started_at": time.time(),
                    "status": "completed",
                    "node_metadata": None,
                }
            )

    asyncio.run(_row())
    result = leg_client.get(f"/api/launches/{INV}/result", headers=AUTH)
    assert result.status_code == 200, result.text
    assert result.json()["outputs"] == kept

    digest = _digest(b"findings")
    blob = leg_client.get(f"/api/leg-blobs/{digest}", headers=AUTH)
    assert blob.status_code == 200, blob.text
    assert blob.content == b"findings"
    assert blob.headers["content-type"] == "application/octet-stream"
    assert leg_client.get(f"/api/leg-blobs/{'0' * 64}", headers=AUTH).status_code == 404
    assert leg_client.get("/api/leg-blobs/abc", headers=AUTH).status_code == 422
    assert leg_client.get(f"/api/leg-blobs/{digest}").status_code == 401


def test_a_blob_left_unread_by_a_departed_client_has_its_file_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lionhub.serve.daemon.services.launches as svc

    handle = io.BytesIO(b"findings")
    monkeypatch.setattr(leg_host, "enabled", lambda: True)
    monkeypatch.setattr(leg_files, "open_blob", lambda digest: (handle, 8))
    monkeypatch.setattr(leg_files, "refresh_blob", lambda digest: None)
    response = asyncio.run(svc.get_leg_blob(_digest(b"findings")))
    assert not handle.closed

    async def _receive() -> dict:
        return {"type": "http.disconnect"}

    async def _gone(message: dict) -> None:
        raise OSError("the client went away")

    async def _serve() -> None:
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, _receive, _gone)

    try:
        asyncio.run(_serve())
    except Exception:  # how a departed client surfaces differs between server versions
        pass
    assert handle.closed


def test_a_blob_response_takes_its_size_by_name() -> None:
    import lionhub.serve.daemon.services.launches as svc

    with pytest.raises(TypeError):
        svc._BlobResponse(io.BytesIO(b"x"), 1)  # type: ignore[misc]
    response = svc._BlobResponse(io.BytesIO(b"x"), size=1)
    assert response.headers["content-length"] == "1"
    assert response.status_code == 200


def test_a_plain_daemon_serves_no_blob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(leg_host.LEG_HOST_ENV, raising=False)
    monkeypatch.delenv("LIONAGI_STUDIO_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    client = _client(monkeypatch, tmp_path)
    assert client.get(f"/api/leg-blobs/{_digest(b'x')}").status_code == 404
    launch = client.post(
        "/api/launches/",
        json={
            "action_kind": "agent",
            "action_agent": "reviewer",
            "action_prompt": "hi",
            "action_outputs": ["out.md"],
        },
    )
    assert launch.status_code == 422 and "action_outputs" in launch.json()["detail"]
