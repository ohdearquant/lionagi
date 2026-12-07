# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Seeds and artifacts of a version 2 written graph's run (ADR-0069 Amendment 6 H6).

A seed is listed once and copied from that listing, every file checked against it; what a
node leaves in its output directory is copied into the run's artifact store, flat, and only
regular files with one link are taken.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from lionhub.orchestration.flow import workspace_files
from lionhub.orchestration.flow.workspace_files import (
    SEED_LISTINGS_DIRNAME,
    WorkspaceFileError,
    artifact_dir_digest,
    collect_artifacts,
    copy_seed,
    file_digest,
    list_seed,
    open_replacing,
    read_seed_listing,
    replace_file,
    seed_listing_record,
    valid_artifact_records,
    valid_seed_listing,
    valid_seed_record,
    write_seed_listing,
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _seed(tmp_path: Path) -> Path:
    seed = tmp_path / "seed"
    (seed / "b" / "c").mkdir(parents=True)
    (seed / "a.txt").write_bytes(b"alpha")
    (seed / "b" / "c" / "d.txt").write_bytes(b"delta!")
    (seed / "b" / "e.sh").write_bytes(b"echo e")
    (seed / "b" / "e.sh").chmod(0o755)
    return seed


def _refusal(seed: Path) -> WorkspaceFileError:
    with pytest.raises(WorkspaceFileError) as caught:
        list_seed(str(seed))
    return caught.value


def test_a_seed_is_listed_with_each_directory_before_what_it_holds_in_name_order(tmp_path):
    seed = _seed(tmp_path)

    listing = list_seed(str(seed))

    assert listing == {
        "path": str(seed),
        "bytes": 17,
        "dirs": ["b", "b/c"],
        "files": [
            {"path": "a.txt", "size": 5, "sha256": _sha(b"alpha")},
            {"path": "b/c/d.txt", "size": 6, "sha256": _sha(b"delta!")},
            {"path": "b/e.sh", "size": 6, "sha256": _sha(b"echo e")},
        ],
    }
    assert valid_seed_listing(listing)


def test_a_seed_that_is_missing_or_a_link_is_refused(tmp_path):
    seed = _seed(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(seed)

    assert _refusal(link).rule == "seed"
    assert _refusal(tmp_path / "absent").rule == "seed"


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "unreadable"])
def test_a_seed_holding_anything_but_directories_and_single_link_files_is_refused(tmp_path, kind):
    seed = _seed(tmp_path)
    entry = seed / "b" / "z"
    if kind == "symlink":
        entry.symlink_to(seed / "a.txt")
    elif kind == "hardlink":
        os.link(seed / "a.txt", entry)
    elif kind == "fifo":
        os.mkfifo(entry)
    else:
        if os.geteuid() == 0:
            pytest.skip("root reads a file without read permission")
        entry.write_bytes(b"z")
        entry.chmod(0)

    refusal = _refusal(seed)

    assert refusal.rule == "seed-entry"
    # The hard link is met first as a.txt, the file it shares with b/z.
    assert ("'a.txt'" if kind == "hardlink" else "'b/z'") in str(refusal)
    if kind == "unreadable":
        # A regular file that does not open is named as unreadable, not by its kind.
        assert "which is unreadable: " in str(refusal)


def test_a_seed_past_its_file_or_byte_limit_is_refused(tmp_path, monkeypatch):
    seed = _seed(tmp_path)
    monkeypatch.setattr(workspace_files, "MAX_SEED_FILES", 2)
    assert _refusal(seed).rule == "seed-too-large"

    monkeypatch.setattr(workspace_files, "MAX_SEED_FILES", 3)
    monkeypatch.setattr(workspace_files, "MAX_SEED_BYTES", 16)
    refusal = _refusal(seed)
    assert (refusal.rule, "more than 16 bytes" in str(refusal)) == ("seed-too-large", True)

    monkeypatch.setattr(workspace_files, "MAX_SEED_BYTES", 17)
    assert list_seed(str(seed))["bytes"] == 17


def test_a_seed_is_copied_owner_only_and_only_the_files_listed(tmp_path):
    seed = _seed(tmp_path)
    listing = list_seed(str(seed))
    (seed / "added.txt").write_bytes(b"later")
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)

    copy_seed(listing, workspace)

    assert sorted(str(p.relative_to(workspace)) for p in workspace.rglob("*")) == [
        "a.txt",
        "b",
        "b/c",
        "b/c/d.txt",
        "b/e.sh",
    ]
    assert (workspace / "b" / "c" / "d.txt").read_bytes() == b"delta!"
    assert (_mode(workspace / "b"), _mode(workspace / "b" / "c")) == (0o700, 0o700)
    assert (_mode(workspace / "a.txt"), _mode(workspace / "b" / "e.sh")) == (0o600, 0o700)


@pytest.mark.parametrize(
    "change", ["content", "size", "grown-past-a-read", "symlink", "removed", "seed-link"]
)
def test_a_seed_that_changed_since_it_was_listed_is_not_copied_past_the_change(
    tmp_path, monkeypatch, change
):
    seed = _seed(tmp_path)
    listing = list_seed(str(seed))
    target = seed / "b" / "c" / "d.txt"
    if change == "content":
        target.write_bytes(b"DELTA!")
    elif change == "size":
        target.write_bytes(b"delta!!")
    elif change == "grown-past-a-read":
        # Read three bytes at a time, the six listed end on a read; the seventh is still read.
        monkeypatch.setattr(workspace_files, "_CHUNK", 3)
        target.write_bytes(b"delta!!")
    elif change == "symlink":
        target.unlink()
        target.symlink_to(seed / "a.txt")
    elif change == "removed":
        target.unlink()
    else:
        seed.rename(tmp_path / "moved")
        seed.symlink_to(tmp_path / "moved")
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)

    with pytest.raises(WorkspaceFileError) as caught:
        copy_seed(listing, workspace)

    assert caught.value.rule == "seed.changed"
    assert not (workspace / "b" / "e.sh").exists()


@pytest.mark.parametrize(
    "broken",
    [
        {"path": "relative/seed"},
        {"dirs": ["../out"]},
        {"files": [{"path": "a/../../x", "size": 1, "sha256": "0" * 64}]},
        {"files": [{"path": "a", "size": 1, "sha256": "Z" * 64}]},
        {"files": [{"path": "a", "size": True, "sha256": "0" * 64}]},
        {"files": [{"path": "/etc/passwd", "size": 1, "sha256": "0" * 64}]},
        {"files": [{"path": "a", "size": 1, "sha256": "0" * 63}]},
        {"dirs": [""]},
        {"bytes": "17"},
        {"extra": 1},
    ],
)
def test_a_seed_listing_with_a_path_outside_the_seed_or_a_bad_field_is_not_valid(tmp_path, broken):
    listing = {**list_seed(str(_seed(tmp_path))), **broken}

    assert not valid_seed_listing(listing)


def _kept(tmp_path: Path) -> tuple[dict, Path, dict, Path]:
    """A seed's listing kept in a run directory: the listing, the run directory, the plan
    entry's record of it and the file it is kept in."""
    listing = list_seed(str(_seed(tmp_path)))
    run = tmp_path / "run"
    run.mkdir()
    return listing, run, seed_listing_record(listing), write_seed_listing(run, listing)


def test_a_seed_listing_is_kept_owner_only_under_its_digest_and_read_back(tmp_path):
    listing, run, record, kept = _kept(tmp_path)

    data = json.dumps(listing, sort_keys=True, separators=(",", ":")).encode()
    assert record == {"path": listing["path"], "sha256": _sha(data)}
    assert valid_seed_record(record)
    assert kept == run / SEED_LISTINGS_DIRNAME / f"{record['sha256']}.json"
    assert kept.read_bytes() == data
    assert (_mode(kept), _mode(kept.parent)) == (0o600, 0o700)
    assert read_seed_listing(run, record) == listing
    # The same listing written again, as by a second flow node with that seed, is kept.
    assert write_seed_listing(run, listing) == kept
    assert kept.read_bytes() == data


@pytest.mark.parametrize("standing", ["other bytes", "symlink"])
def test_a_seed_listing_is_never_written_over_what_stands_under_its_name(tmp_path, standing):
    listing, run, record, kept = _kept(tmp_path)
    kept.unlink()
    if standing == "other bytes":
        kept.write_bytes(b"{}")
    else:
        (tmp_path / "elsewhere.json").write_bytes(b"{}")
        kept.symlink_to(tmp_path / "elsewhere.json")

    with pytest.raises(WorkspaceFileError) as caught:
        write_seed_listing(run, listing)

    assert caught.value.rule == "seed-listing"
    assert ("already exists" if standing == "other bytes" else "cannot be read") in str(
        caught.value
    )
    if standing == "symlink":
        assert (tmp_path / "elsewhere.json").read_bytes() == b"{}"


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ("no directory", "cannot be opened"),
        ("no file", "cannot be read"),
        ("symlink", "cannot be read"),
        ("tampered", "does not match the digest"),
        ("not json", "is not a listing of the seed"),
        ("not a listing", "is not a listing of the seed"),
        ("another seed", "is not a listing of the seed"),
    ],
)
def test_a_seed_listing_that_is_not_the_one_its_record_names_is_refused(tmp_path, change, says):
    listing, run, record, kept = _kept(tmp_path)
    if change == "no directory":
        kept.unlink()
        kept.parent.rmdir()
    elif change == "no file":
        kept.unlink()
    elif change == "symlink":
        copy = tmp_path / "copy.json"
        copy.write_bytes(kept.read_bytes())
        kept.unlink()
        kept.symlink_to(copy)
    elif change == "tampered":
        kept.write_bytes(kept.read_bytes().replace(b"a.txt", b"A.txt"))
    elif change in ("not json", "not a listing"):
        # Bytes that match the digest the record names, so only their content is wrong.
        data = b"not json" if change == "not json" else b'{"path": "/seed"}'
        record = {**record, "sha256": _sha(data)}
        (kept.parent / f"{record['sha256']}.json").write_bytes(data)
    else:
        record = {**record, "path": str(tmp_path / "another")}

    with pytest.raises(WorkspaceFileError) as caught:
        read_seed_listing(run, record)

    assert caught.value.rule == "seed-listing"
    assert says in str(caught.value)


@pytest.mark.parametrize(
    "record",
    [
        None,
        {"path": "/seed"},
        {"path": "seed", "sha256": "0" * 64},
        {"path": "/seed", "sha256": "0" * 63},
        {"path": "/seed", "sha256": "Z" * 64},
        {"path": "/seed", "sha256": "0" * 64, "bytes": 1},
        {"path": "/seed", "bytes": 0, "dirs": [], "files": []},
    ],
    ids=[
        "none",
        "no-digest",
        "relative-path",
        "short-digest",
        "not-hex",
        "extra-field",
        "a-whole-listing",
    ],
)
def test_a_seed_record_of_another_shape_is_not_valid(record):
    assert not valid_seed_record(record)
    assert valid_seed_record({"path": "/seed", "sha256": "0" * 64})


def _output(tmp_path: Path) -> Path:
    output = tmp_path / "output"
    output.mkdir()
    (output / "b.txt").write_bytes(b"bravo")
    (output / "a.txt").write_bytes(b"alpha")
    return output


def _collect(tmp_path: Path, output: Path, **kwargs):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    return collect_artifacts(
        output, state, node="F/item/w", execution=2, owner="item 'F/item'", **kwargs
    )


def test_an_output_directory_is_collected_into_the_store_under_its_node_and_execution(
    tmp_path,
):
    collection = _collect(tmp_path, _output(tmp_path))

    store = tmp_path / "state" / "artifact-store" / "F" / "item" / "w" / "2"
    assert (collection.reason, collection.message) == (None, None)
    assert list(collection.artifacts) == [
        {
            "name": "a.txt",
            "path": str(store / "a.txt"),
            "size": 5,
            "sha256": _sha(b"alpha"),
            "node": "F/item/w",
        },
        {
            "name": "b.txt",
            "path": str(store / "b.txt"),
            "size": 5,
            "sha256": _sha(b"bravo"),
            "node": "F/item/w",
        },
    ]
    assert (store / "b.txt").read_bytes() == b"bravo"
    assert _mode(store / "a.txt") == 0o600
    for directory in (store, store.parent, tmp_path / "state" / "artifact-store"):
        assert _mode(directory) == 0o700
    assert valid_artifact_records(list(collection.artifacts))


def test_a_missing_output_directory_holds_no_artifact(tmp_path):
    collection = _collect(tmp_path, tmp_path / "never-made")

    assert (collection.artifacts, collection.reason) == ((), None)
    assert not (tmp_path / "state" / "artifact-store").exists()


@pytest.mark.parametrize("kind", ["subdirectory", "symlink", "hardlink", "fifo"])
def test_an_entry_that_is_not_a_single_link_file_stops_collection_keeping_what_came_before(
    tmp_path, kind
):
    output = _output(tmp_path)
    entry = output / "am"
    if kind == "subdirectory":
        entry.mkdir()
    elif kind == "symlink":
        entry.symlink_to(output / "b.txt")
    elif kind == "hardlink":
        os.link(tmp_path / "output" / "b.txt", tmp_path / "outside")
        entry.write_bytes(b"")
    else:
        os.mkfifo(entry)

    collection = _collect(tmp_path, output)

    assert collection.reason == "artifact.collection"
    if kind == "hardlink":
        # b.txt has a second link outside the directory; a.txt and am came before it.
        assert [a["name"] for a in collection.artifacts] == ["a.txt", "am"]
        assert "'b.txt'" in collection.message
    else:
        assert [a["name"] for a in collection.artifacts] == ["a.txt"]
        assert "'am'" in collection.message


def test_an_output_directory_that_is_a_link_is_not_collected(tmp_path):
    output = _output(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(output)

    collection = _collect(tmp_path, link)

    assert (collection.artifacts, collection.reason) == ((), "artifact.collection")


def test_the_limits_count_what_the_items_other_nodes_left(tmp_path, monkeypatch):
    output = _output(tmp_path)
    monkeypatch.setattr(workspace_files, "MAX_ARTIFACT_FILES", 3)
    monkeypatch.setattr(workspace_files, "MAX_ARTIFACT_BYTES", 100)

    by_files = _collect(tmp_path, output, used_files=2)
    assert ([a["name"] for a in by_files.artifacts], by_files.reason) == (
        ["a.txt"],
        "artifact.limit",
    )
    assert "item 'F/item' would leave more than 3 artifact files" in by_files.message

    by_bytes = collect_artifacts(
        output,
        tmp_path / "state",
        node="top",
        execution=1,
        owner="node 'top'",
        used_bytes=91,
    )
    assert ([a["name"] for a in by_bytes.artifacts], by_bytes.reason) == (
        ["a.txt"],
        "artifact.limit",
    )
    assert "node 'top' would leave more than 100 bytes" in by_bytes.message

    exact = collect_artifacts(
        output, tmp_path / "state", node="top", execution=2, owner="node 'top'", used_bytes=90
    )
    assert (len(exact.artifacts), exact.reason) == (2, None)


@pytest.mark.parametrize(
    "records",
    [
        None,
        [{"name": "a", "path": "/p", "size": 1, "sha256": "0" * 64}],
        [{"name": "a", "path": "/p", "size": "1", "sha256": "0" * 64, "node": "n"}],
    ],
)
def test_artifact_records_without_their_fields_are_not_valid(records):
    assert not valid_artifact_records(records)


def _digested(tmp_path: Path) -> Path:
    """An output directory holding a file, a subdirectory with a file, and a response file."""
    output = tmp_path / "out"
    (output / "sub").mkdir(parents=True)
    (output / "a.txt").write_bytes(b"alpha")
    (output / "sub" / "b.txt").write_bytes(b"beta")
    (output / "n.md").write_bytes(b"response")
    return output


def _link_in_place_of(path: Path) -> None:
    """Put a link to a copy of the file *path*, same bytes, where the file was."""
    copy = path.with_name(f"{path.name}.copy")
    copy.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(copy.name)


@pytest.mark.parametrize(
    "change",
    [
        lambda d: (d / "a.txt").write_bytes(b"ALPHA"),
        lambda d: (d / "sub" / "b.txt").unlink(),
        lambda d: (d / "sub" / "c.txt").write_bytes(b""),
        lambda d: (d / "sub" / "n.md").write_bytes(b"only the top entry is left out"),
        lambda d: (d / "empty").mkdir(),
        lambda d: _link_in_place_of(d / "a.txt"),
        lambda d: os.mkfifo(d / "fifo"),
    ],
    ids=["same-size-change", "deleted", "added-empty", "nested-n.md", "new-dir", "link", "fifo"],
)
def test_every_change_below_an_artifact_directory_changes_its_digest(tmp_path, change):
    output = _digested(tmp_path)
    before = artifact_dir_digest(output, skip="n.md")

    change(output)

    assert artifact_dir_digest(output, skip="n.md") != before


def test_the_skipped_top_entry_and_nothing_else_is_left_out_of_the_digest(tmp_path):
    output = _digested(tmp_path)
    before = artifact_dir_digest(output, skip="n.md")

    (output / "n.md").write_bytes(b"another response")

    assert artifact_dir_digest(output, skip="n.md") == before
    assert artifact_dir_digest(output) != before


def test_a_missing_directory_digests_as_an_empty_one_and_a_linked_one_does_not(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    output = _digested(tmp_path)
    (tmp_path / "linked").symlink_to(output)

    assert artifact_dir_digest(tmp_path / "missing") == artifact_dir_digest(empty)
    assert artifact_dir_digest(tmp_path / "linked") != artifact_dir_digest(output)
    assert artifact_dir_digest(tmp_path / "linked") != artifact_dir_digest(empty)


def test_a_link_is_digested_by_its_target_and_never_followed(tmp_path):
    output = _digested(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.txt").write_bytes(b"x")
    (outside / "y.txt").write_bytes(b"y")
    (output / "linked").symlink_to(outside / "x.txt")
    before = artifact_dir_digest(output, skip="n.md")

    (outside / "x.txt").write_bytes(b"changed outside the directory")
    assert artifact_dir_digest(output, skip="n.md") == before

    (output / "linked").unlink()
    (output / "linked").symlink_to(outside / "y.txt")
    assert artifact_dir_digest(output, skip="n.md") != before


def test_a_file_digest_reads_only_a_regular_file(tmp_path):
    output = _digested(tmp_path)
    (output / "linked.md").symlink_to("n.md")

    assert file_digest(output, "n.md") == hashlib.sha256(b"response").hexdigest()
    assert file_digest(output, "absent.md") is None
    assert file_digest(tmp_path / "missing", "n.md") is None
    assert file_digest(output, "linked.md") == "a symbolic link"
    assert file_digest(output, "sub") == "a directory"


def test_a_seed_is_never_copied_over_a_file_already_in_the_workspace(tmp_path):
    seed = _seed(tmp_path)
    listing = list_seed(str(seed))
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    (workspace / "a.txt").write_bytes(b"kept")

    with pytest.raises(FileExistsError):
        copy_seed(listing, workspace)

    assert (workspace / "a.txt").read_bytes() == b"kept"


@pytest.mark.parametrize("race", ["replaced", "grown"])
def test_a_seed_file_changed_between_its_stat_and_its_read_is_refused(tmp_path, monkeypatch, race):
    seed = _seed(tmp_path)
    real = workspace_files._open_regular

    def racing(dir_fd, name):
        if name == "a.txt":
            if race == "replaced":
                # Another file of the same size takes its name.
                (seed / "a.new").write_bytes(b"ALPHA")
                os.replace(seed / "a.new", seed / "a.txt")
            else:
                with open(seed / "a.txt", "ab") as handle:
                    handle.write(b"+")
        return real(dir_fd, name)

    monkeypatch.setattr(workspace_files, "_open_regular", racing)

    refusal = _refusal(seed)

    assert refusal.rule == "seed-entry"
    assert "'a.txt' changed while it was listed" in str(refusal)


def test_a_file_that_grows_while_it_is_collected_stops_collection(tmp_path, monkeypatch):
    output = _output(tmp_path)
    real = workspace_files._open_regular

    def growing(dir_fd, name):
        opened = real(dir_fd, name)
        if name == "b.txt":
            with open(output / "b.txt", "ab") as handle:
                handle.write(b"+")
        return opened

    monkeypatch.setattr(workspace_files, "_open_regular", growing)

    collection = _collect(tmp_path, output)

    assert ([a["name"] for a in collection.artifacts], collection.reason) == (
        ["a.txt"],
        "artifact.collection",
    )
    assert "'b.txt' changed while it was collected" in collection.message
    # The store keeps only what the collection lists.
    store = tmp_path / "state" / "artifact-store" / "F" / "item" / "w" / "2"
    assert sorted(p.name for p in store.iterdir()) == ["a.txt"]


def test_the_skipped_name_is_checked_and_left_out_of_the_collection(tmp_path, monkeypatch):
    output = _output(tmp_path)
    # Left out, it takes no share of the limits either.
    monkeypatch.setattr(workspace_files, "MAX_ARTIFACT_FILES", 1)

    collection = _collect(tmp_path, output, skip="b.txt")

    assert ([a["name"] for a in collection.artifacts], collection.reason) == (["a.txt"], None)
    store = tmp_path / "state" / "artifact-store" / "F" / "item" / "w" / "2"
    assert sorted(p.name for p in store.iterdir()) == ["a.txt"]


def test_the_skipped_name_is_refused_when_it_is_not_a_regular_file(tmp_path):
    output = _output(tmp_path)
    (output / "b.txt").unlink()
    (output / "b.txt").symlink_to(output / "a.txt")

    collection = _collect(tmp_path, output, skip="b.txt")

    assert collection.reason == "artifact.collection"
    assert "'b.txt', which is a symbolic link" in collection.message


def test_a_copy_cut_short_leaves_nothing_in_the_store(tmp_path, monkeypatch):
    output = _output(tmp_path)

    def failing(source, target, *, limit):
        os.write(target, b"part")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(workspace_files, "_copy_fd", failing)

    collection = _collect(tmp_path, output)

    assert (collection.artifacts, collection.reason) == ((), "artifact.collection")
    assert "No space left on device" in collection.message
    store = tmp_path / "state" / "artifact-store" / "F" / "item" / "w" / "2"
    assert list(store.iterdir()) == []


def _left_under(tmp_path: Path, kind: str) -> tuple[Path, Path]:
    """An output directory holding *kind* under the name ``r.md``, and a directory outside
    it holding ``victim.txt``, which a link under the name points at (or at its directory)."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim.txt").write_text("kept")
    output = tmp_path / "output"
    output.mkdir()
    name = output / "r.md"
    if kind == "file link":
        name.symlink_to(outside / "victim.txt")
    elif kind == "directory link":
        name.symlink_to(outside, target_is_directory=True)
    elif kind == "fifo":
        os.mkfifo(name)
    elif kind == "file":
        name.write_text("earlier")
    return outside, name


@pytest.mark.timeout(60)
@pytest.mark.parametrize("kind", ["nothing", "file", "file link", "directory link", "fifo"])
def test_a_replaced_file_is_a_new_owner_only_file_whatever_stood_under_its_name(tmp_path, kind):
    outside, name = _left_under(tmp_path, kind)

    replace_file(name, b"the response")

    assert stat.S_ISREG(os.lstat(name).st_mode)
    assert _mode(name) == 0o600
    assert name.read_bytes() == b"the response"
    assert sorted(os.listdir(name.parent)) == ["r.md"]
    assert sorted(os.listdir(outside)) == ["victim.txt"]
    assert (outside / "victim.txt").read_text() == "kept"


@pytest.mark.timeout(60)
@pytest.mark.parametrize("kind", ["nothing", "file link", "fifo"])
def test_a_file_opened_replacing_is_written_in_place_of_what_stood_under_its_name(tmp_path, kind):
    outside, name = _left_under(tmp_path, kind)

    with open(open_replacing(name), "w") as handle:
        handle.write("a log line\n")

    assert stat.S_ISREG(os.lstat(name).st_mode)
    assert _mode(name) == 0o600
    assert name.read_text() == "a log line\n"
    assert (outside / "victim.txt").read_text() == "kept"


def test_a_file_that_cannot_replace_its_name_leaves_no_temporary_file(tmp_path):
    output = tmp_path / "output"
    (output / "r.md").mkdir(parents=True)
    (output / "r.md" / "kept.txt").write_text("kept")

    with pytest.raises(OSError):
        replace_file(output / "r.md", b"the response")

    assert sorted(os.listdir(output)) == ["r.md"]
    assert (output / "r.md" / "kept.txt").read_text() == "kept"


def test_a_file_is_not_replaced_through_a_directory_that_is_a_link(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "output").symlink_to(outside, target_is_directory=True)

    with pytest.raises(OSError):
        replace_file(tmp_path / "output" / "r.md", b"the response")

    assert list(outside.iterdir()) == []
