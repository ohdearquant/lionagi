# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""``li state report-old-names``: the stored class names lionagi 2.0.0 rewrites, read-only."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import text

from lionagi.migration.convert import Mapping
from lionhub.serve.cli import state as state_cli
from lionhub.serve.cli._state_old_names import (
    METADATA_COLUMN,
    TYPE_COLUMN,
    OldName,
    find_old_names,
)
from lionhub.state import db as db_module
from lionhub.state.db import StateDB

OLD_FORM = "lionagi.work.form.WorkForm"
NEW_FORM = "lionhub.orchestration.work.form.WorkForm"
INSTRUCTION = "lionagi.protocols.messages.instruction.Instruction"
# An old name with a message_types row that no message points at.
UNUSED = "lionagi.work.form.Unused"
NEW_UNUSED = "lionhub.orchestration.work.form.Unused"


def _class(name) -> str:
    return json.dumps({"lion_class": name})


# (id, message_types row, node_metadata). Two messages name the old class in both places; one
# names it only in its metadata, so the two places disagree; the rest hold a current name, no
# name, or metadata that is malformed, not an object or not a string.
_MESSAGES = (
    ("a", 9001, _class(OLD_FORM)),
    ("b", 9001, _class(OLD_FORM)),
    ("c", 2, _class(INSTRUCTION)),
    ("d", 2, _class(OLD_FORM)),
    ("e", 2, "not json"),
    ("f", 2, "[1]"),
    ("g", 2, _class(5)),
    ("h", 2, None),
)


async def _seed(path: Path) -> None:
    """The messages above, and an old class name no message uses."""
    async with StateDB(path) as db:
        async with db.transaction() as conn:
            for type_id, name in ((9001, OLD_FORM), (9002, UNUSED)):
                await conn.execute(
                    text("INSERT INTO message_types (type_id, lion_class) VALUES (:id, :name)"),
                    {"id": type_id, "name": name},
                )
            for ident, type_id, metadata in _MESSAGES:
                await conn.execute(
                    text(
                        "INSERT INTO messages (id, created_at, node_metadata, content, role, "
                        "lion_class) VALUES (:id, 1.0, :metadata, '{}', 'user', :type_id)"
                    ),
                    {"id": ident, "type_id": type_id, "metadata": metadata},
                )


_FOUND = [
    OldName(column=TYPE_COLUMN, old=UNUSED, new=NEW_UNUSED, messages=0),
    OldName(column=TYPE_COLUMN, old=OLD_FORM, new=NEW_FORM, messages=2),
    OldName(column=METADATA_COLUMN, old=OLD_FORM, new=NEW_FORM, messages=3),
]


def _snapshot(directory: Path) -> dict[str, str]:
    """Every file in ``directory`` with the sha256 of its bytes."""
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(directory.iterdir())
        if p.is_file()
    }


_EMPTY = hashlib.sha256(b"").hexdigest()


def _assert_nothing_written(before: dict[str, str], after: dict[str, str]) -> None:
    """The store file is byte for byte the same, and nothing waits to be written into it.

    A read-only open of a store in WAL mode creates the ``-wal`` and ``-shm`` files SQLite reads
    beside it when none exist. That is allowed; a ``-wal`` file holding anything is not.
    """
    assert after["state.db"] == before["state.db"]
    for name, digest in after.items():
        if name in before:
            assert digest == before[name], name
        else:
            assert name in ("state.db-wal", "state.db-shm"), name
    assert after.get("state.db-wal", _EMPTY) == before.get("state.db-wal", _EMPTY)


@pytest.mark.asyncio
async def test_a_sqlite_store_is_reported_and_left_byte_for_byte_unchanged(tmp_path):
    path = tmp_path / "state.db"
    await _seed(path)
    before = _snapshot(tmp_path)
    assert "state.db" in before
    found = await find_old_names(StateDB(path), Mapping.load())
    assert found == _FOUND
    _assert_nothing_written(before, _snapshot(tmp_path))


@pytest.mark.asyncio
async def test_the_unchanged_check_catches_a_write(tmp_path):
    path = tmp_path / "state.db"
    await _seed(path)
    before = _snapshot(tmp_path)
    async with StateDB(path) as db:
        async with db.transaction() as conn:
            await conn.execute(text("DELETE FROM messages WHERE id = 'c'"))
    with pytest.raises(AssertionError):
        _assert_nothing_written(before, _snapshot(tmp_path))


@pytest.mark.asyncio
async def test_a_missing_store_reports_nothing_and_is_not_created(tmp_path):
    path = tmp_path / "state.db"
    assert await find_old_names(StateDB(path), Mapping.load()) is None
    assert list(tmp_path.iterdir()) == []


def _parser():
    parser = argparse.ArgumentParser()
    state_cli.add_state_subparser(parser.add_subparsers(dest="command", required=True))
    return parser


def _use_store(monkeypatch, path: Path) -> None:
    unset = db_module.settings.model_copy(update={"LIONAGI_STATE_DB_URL": None})
    monkeypatch.setattr(db_module, "settings", unset)
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", path)


def test_the_command_prints_each_old_name_with_its_new_name_and_count(
    tmp_path, monkeypatch, capsys
):
    from lionagi.ln.concurrency import run_async

    path = tmp_path / "state.db"
    run_async(_seed(path))
    before = _snapshot(tmp_path)
    _use_store(monkeypatch, path)
    args = _parser().parse_args(["state", "report-old-names"])
    assert state_cli.run_state(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:4] == [
        "column\told_name\tnew_name\tmessages",
        f"{TYPE_COLUMN}\t{UNUSED}\t{NEW_UNUSED}\t0",
        f"{TYPE_COLUMN}\t{OLD_FORM}\t{NEW_FORM}\t2",
        f"{METADATA_COLUMN}\t{OLD_FORM}\t{NEW_FORM}\t3",
    ]
    assert lines[4].startswith("2 stored class name(s) are rewritten by mapping ")
    assert lines[4].endswith("The store was not changed.")
    assert len(lines) == 5
    _assert_nothing_written(before, _snapshot(tmp_path))


def test_the_command_says_when_there_is_no_store(tmp_path, monkeypatch, capsys):
    _use_store(monkeypatch, tmp_path / "state.db")
    args = _parser().parse_args(["state", "report-old-names"])
    assert state_cli.run_state(args) == 0
    out = capsys.readouterr().out
    assert out.startswith("No state store at ") and "no stored name needs converting" in out
    assert list(tmp_path.iterdir()) == []


def test_the_command_says_when_no_stored_name_needs_converting(tmp_path, monkeypatch, capsys):
    from lionagi.ln.concurrency import run_async

    path = tmp_path / "state.db"

    async def create():
        async with StateDB(path):
            pass

    run_async(create())
    _use_store(monkeypatch, path)
    args = _parser().parse_args(["state", "report-old-names"])
    assert state_cli.run_state(args) == 0
    assert capsys.readouterr().out == (
        "No stored message class name needs converting for lionagi 2.0.0.\n"
    )
