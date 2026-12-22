# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""One codex listing per home at a time, and its answer shared for a stated interval.

Checks of the same codex home that start together run ``codex debug models`` once; the checks
after it within ``_SHARED_INTERVAL`` seconds reuse its answer and say how old it is. Only a
record holding a list fetched during its own check can refuse a model.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import threading
import time

import pytest

import lionhub.providers.model_availability as availability
import lionhub.providers.openai._codex_profile as codex_profile
import lionhub.providers.openai.codex as codex_mod
from lionagi import _paths
from lionhub.providers.model_availability import check_model_availability

from .test_model_availability import _env, write_fake_codex


@pytest.fixture
def lionagi_home(tmp_path, monkeypatch):
    home = tmp_path / "lionagi-home"
    monkeypatch.setattr(_paths, "LIONAGI_HOME", home)
    return home


@pytest.fixture
def codex(tmp_path, monkeypatch, lionagi_home):
    """The fake codex CLI, and a signed-in codex home it lists for."""
    cli = write_fake_codex(tmp_path / "codex")
    monkeypatch.setattr(codex_mod, "CODEX_CLI", str(cli))
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "auth.json").write_text("{}")
    return cli, home


def _calls(home) -> int:
    path = home / "calls"
    return len(path.read_text().splitlines()) if path.exists() else 0


def _record(lionagi_home, home):
    name = hashlib.sha256(str(home.resolve()).encode("utf-8", "surrogateescape")).hexdigest()
    return lionagi_home / "model-lists" / f"{name}.json"


def _plant(lionagi_home, home, **change):
    """A record of the interval, 30 seconds old, whose list refuses ``gpt-listed``."""
    record = _record(lionagi_home, home)
    record.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    body = {
        "version": 1,
        "home": str(home.resolve()),
        "finished": time.time() - 30,
        "slugs": ["gpt-other"],
        "reason": None,
    }
    body.update(change)
    record.write_text(json.dumps(body))
    os.chmod(record, 0o600)
    return record


async def _together(models, env):
    return await asyncio.gather(
        *(check_model_availability("codex", model, env=env) for model in models)
    )


def test_checks_that_start_together_list_once_and_share_the_answer(codex):
    _cli, home = codex
    answers = asyncio.run(_together(["gpt-listed"] * 3, _env(home, FAKE_DELAY="1")))

    assert _calls(home) == 1
    assert [a.availability for a in answers] == ["available"] * 3
    shared = [a for a in answers if "earlier by another run's check" in a.reason]
    assert len(shared) == 2


CHILD = """
import asyncio, json, sys
import lionhub.providers.openai.codex as codex_mod
from lionhub.providers.model_availability import check_model_availability
codex_mod.CODEX_CLI = sys.argv[1]
answer = asyncio.run(check_model_availability("codex", sys.argv[2], env=json.loads(sys.argv[3])))
print(json.dumps([answer.availability, answer.reason]))
"""


def test_run_starts_in_separate_processes_list_once(codex, lionagi_home):
    cli, home = codex
    env = {**os.environ, "LIONAGI_HOME": str(lionagi_home)}
    check_env = json.dumps(_env(home, FAKE_DELAY="2"))
    children = [
        subprocess.Popen(
            [sys.executable, "-c", CHILD, str(cli), model, check_env],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for model in ("gpt-listed", "gpt-hidden", "gpt-other")
    ]
    answers = []
    for child in children:
        out, err = child.communicate(timeout=60)
        assert child.returncode == 0, err
        answers.append(json.loads(out))

    assert _calls(home) == 1
    assert [availability for availability, _ in answers] == [
        "available",
        "available",
        "unavailable",
    ]
    assert sum("earlier by another run's check" in reason for _, reason in answers) == 2


@pytest.mark.parametrize(("refusals", "shared"), [(1, True), (1000, False)])
def test_a_lock_another_process_is_creating_is_opened_again(
    codex, lionagi_home, monkeypatch, refusals, shared
):
    # macOS answers ENOENT to a process that creates the lock while another one does.
    _cli, home = codex
    real, refused = os.open, []

    def beaten_to_it(path, flags, *args, **kwargs):
        if str(path).endswith(".lock") and flags & os.O_CREAT and len(refused) < refusals:
            refused.append(path)
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
        return real(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", beaten_to_it)
    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert answer.availability == "available"
    assert _calls(home) == 1
    # The answer is shared once the lock is had; a lock that never opens leaves the check on its own.
    assert _record(lionagi_home, home).exists() is shared
    assert len(refused) == (refusals if shared else availability._LOCK_OPENS)


def test_a_shared_refusal_names_the_model_and_the_age_of_the_list(codex):
    _cli, home = codex
    first = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))
    refused = asyncio.run(check_model_availability("codex", "gpt-other", env=_env(home)))

    assert first.availability == "available"
    assert first.reason == "the account's model list names it"
    assert refused.availability == "unavailable"
    assert "'gpt-other'" in refused.reason
    assert "s earlier by another run's check of this account" in refused.reason
    assert _calls(home) == 1


def test_an_unknown_answer_is_shared_so_a_stall_costs_one_timeout(codex, monkeypatch):
    _cli, home = codex
    monkeypatch.setattr(availability, "_LISTING_TIMEOUT", 0.5)
    started = time.monotonic()
    answers = asyncio.run(_together(["gpt-listed"] * 3, _env(home, FAKE_MODE="sleep")))

    assert time.monotonic() - started < 5
    assert _calls(home) == 1
    assert [a.availability for a in answers] == ["unknown"] * 3
    assert all("did not answer" in a.reason for a in answers)
    assert sum("the answer of a check made" in a.reason for a in answers) == 2


@pytest.mark.parametrize(
    "change",
    [
        {"finished": -61},
        {"finished": 30},
        {"home": "/elsewhere"},
        {"version": 2},
        {"slugs": []},
        {"slugs": ["gpt-listed", 7]},
        {"slugs": None, "reason": ""},
        {"reason": "both"},
        {"finished": True},
    ],
    ids=[
        "older-than-the-interval",
        "stamped-in-the-future",
        "another-home",
        "another-version",
        "empty-list",
        "not-text",
        "no-list-no-reason",
        "list-and-reason",
        "not-a-time",
    ],
)
def test_a_record_it_cannot_use_is_ignored_and_the_check_lists(codex, lionagi_home, change):
    _cli, home = codex
    record = _record(lionagi_home, home)
    record.parent.mkdir(mode=0o700, parents=True)
    body = {
        "version": 1,
        "home": str(home.resolve()),
        "finished": 0,
        "slugs": ["gpt-other"],
        "reason": None,
    }
    body.update(change)
    if not isinstance(body["finished"], bool):
        body["finished"] = time.time() + body["finished"]
    record.write_text(json.dumps(body))
    os.chmod(record, 0o600)

    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert _calls(home) == 1
    assert answer.availability == "available"
    assert answer.reason == "the account's model list names it"


def test_a_record_whose_time_is_too_large_for_a_float_is_ignored(codex, lionagi_home):
    _cli, home = codex
    record = _record(lionagi_home, home)
    record.parent.mkdir(mode=0o700, parents=True)
    record.write_text(
        json.dumps(
            {
                "version": 1,
                "home": str(home.resolve()),
                "finished": 10**400,
                "slugs": ["gpt-other"],
                "reason": None,
            }
        )
    )
    os.chmod(record, 0o600)

    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert _calls(home) == 1
    assert answer.availability == "available"
    assert answer.reason == "the account's model list names it"


def test_a_record_of_the_interval_is_used_without_listing(codex, lionagi_home):
    _cli, home = codex
    _plant(lionagi_home, home)

    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert _calls(home) == 0
    assert answer.availability == "unavailable"
    assert "fetched 30s earlier by another run's check" in answer.reason


def test_a_check_that_cannot_get_the_lock_in_time_answers_unknown(codex, lionagi_home, monkeypatch):
    _cli, home = codex
    monkeypatch.setattr(availability, "_LISTING_TIMEOUT", 0.2)
    monkeypatch.setattr(availability, "_LOCK_GRACE", 0.1)
    lock = _record(lionagi_home, home).with_suffix(".lock")
    lock.parent.mkdir(mode=0o700, parents=True)
    with open(lock, "w") as held:
        # Made as a check makes its lock: the current user's alone.
        os.chmod(lock, 0o600)
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert answer.availability == "unknown"
    assert "did not finish within" in answer.reason
    assert _calls(home) == 0


def test_without_a_place_for_the_record_the_check_lists_on_its_own(codex, tmp_path, monkeypatch):
    _cli, home = codex
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("")
    monkeypatch.setattr(_paths, "LIONAGI_HOME", blocked)

    first = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))
    second = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert [first.availability, second.availability] == ["available", "available"]
    assert _calls(home) == 2


def test_the_record_holds_the_list_and_no_account_detail(codex, lionagi_home):
    _cli, home = codex
    asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    record = json.loads(_record(lionagi_home, home).read_text())
    assert set(record) == {"version", "home", "finished", "slugs", "reason"}
    assert record["slugs"] == ["gpt-hidden", "gpt-listed"]
    assert record["reason"] is None


# The record is evidence a later run acts on, so only one its own user wrote is taken.


def test_the_record_and_its_directory_are_the_owners_alone(codex, lionagi_home):
    _cli, home = codex
    asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    record = _record(lionagi_home, home)
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert stat.S_IMODE(record.parent.stat().st_mode) == 0o700
    assert sorted(p.name for p in record.parent.iterdir()) == sorted(
        [record.name, record.with_suffix(".lock").name]
    )


@pytest.mark.parametrize(
    "mode",
    [0o620, 0o602, 0o640, 0o604],
    ids=["group-writable", "other-writable", "group-readable", "other-readable"],
)
def test_a_record_others_may_read_or_write_is_ignored(codex, lionagi_home, mode):
    _cli, home = codex
    os.chmod(_plant(lionagi_home, home), mode)

    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert _calls(home) == 1
    assert answer.availability == "available"
    assert answer.reason == "the account's model list names it"


def test_a_record_another_user_owns_is_ignored(codex, lionagi_home, monkeypatch):
    _cli, home = codex
    _plant(lionagi_home, home)
    real = os.getuid
    monkeypatch.setattr(os, "getuid", lambda: real() + 1)

    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert _calls(home) == 1
    assert answer.availability == "available"


def test_a_record_reached_through_a_link_is_ignored_and_the_link_is_not_written_through(
    codex, lionagi_home, tmp_path
):
    _cli, home = codex
    planted = _plant(lionagi_home, home)
    elsewhere = tmp_path / "elsewhere.json"
    planted.rename(elsewhere)
    before = elsewhere.read_text()
    planted.symlink_to(elsewhere)

    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert _calls(home) == 1
    assert answer.availability == "available"
    assert elsewhere.read_text() == before
    assert not planted.is_symlink()
    assert json.loads(planted.read_text())["slugs"] == ["gpt-hidden", "gpt-listed"]


def test_a_temporary_name_already_taken_is_not_written_through(codex, lionagi_home, monkeypatch):
    _cli, home = codex
    record = _record(lionagi_home, home)
    record.parent.mkdir(mode=0o700, parents=True)
    monkeypatch.setattr(availability.secrets, "token_hex", lambda _n: "0" * 16)
    taken = record.with_name(f"{record.name}.{os.getpid()}.{'0' * 16}.tmp")
    taken.write_text("planted")

    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert answer.availability == "available"
    assert taken.read_text() == "planted"
    assert not record.exists()


def test_a_lock_reached_through_a_link_is_not_followed(codex, lionagi_home, tmp_path):
    _cli, home = codex
    record = _record(lionagi_home, home)
    record.parent.mkdir(mode=0o700, parents=True)
    elsewhere = tmp_path / "elsewhere.lock"
    record.with_suffix(".lock").symlink_to(elsewhere)

    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert answer.availability == "available"
    assert _calls(home) == 1
    assert not elsewhere.exists()
    assert not record.exists()


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_an_entry_another_user_owns_is_not_private(tmp_path, monkeypatch, kind):
    entry = tmp_path / "entry"
    if kind == "file":
        entry.write_text("{}")
        os.chmod(entry, 0o600)
        private = availability._private_file
    else:
        entry.mkdir(mode=0o700)
        private = availability._private_directory
    assert private(os.lstat(entry))

    real = os.getuid
    monkeypatch.setattr(os, "getuid", lambda: real() + 1)
    assert not private(os.lstat(entry))


def test_a_lock_others_may_use_is_not_taken(codex, lionagi_home):
    _cli, home = codex
    record = _record(lionagi_home, home)
    record.parent.mkdir(mode=0o700, parents=True)
    lock = record.with_suffix(".lock")
    lock.write_text("")
    os.chmod(lock, 0o644)

    first = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))
    second = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert [first.availability, second.availability] == ["available", "available"]
    assert _calls(home) == 2
    assert not record.exists()


def test_a_record_that_is_not_a_regular_file_does_not_stall_the_check(codex, lionagi_home):
    _cli, home = codex
    record = _record(lionagi_home, home)
    record.parent.mkdir(mode=0o700, parents=True)
    os.mkfifo(record, 0o600)
    answers = []
    check = threading.Thread(
        target=lambda: answers.append(
            asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))
        ),
        daemon=True,
    )

    check.start()
    check.join(timeout=20)
    if check.is_alive():
        # Give the open a writer so the thread can end, then fail.
        with contextlib.suppress(OSError):
            os.close(os.open(record, os.O_WRONLY | os.O_NONBLOCK))
        check.join(timeout=20)
        pytest.fail("the check waited on a FIFO at the record path")

    assert [answer.availability for answer in answers] == ["available"]
    assert _calls(home) == 1


def test_a_directory_others_may_use_is_not_shared(codex, lionagi_home):
    _cli, home = codex
    record = _plant(lionagi_home, home)
    os.chmod(record.parent, 0o755)

    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert _calls(home) == 1
    assert answer.availability == "available"
    assert json.loads(record.read_text())["slugs"] == ["gpt-other"]


def test_a_directory_reached_through_a_link_is_not_shared(codex, lionagi_home, tmp_path):
    _cli, home = codex
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    lionagi_home.mkdir()
    (lionagi_home / "model-lists").symlink_to(elsewhere)

    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert _calls(home) == 1
    assert answer.availability == "available"
    assert list(elsewhere.iterdir()) == []


def test_a_directory_renamed_after_its_check_is_still_the_one_used(
    codex, lionagi_home, tmp_path, monkeypatch
):
    """The directory is checked as opened and used through that descriptor, so replacing its
    entry with a link right after the check moves neither the lock nor the record."""
    _cli, home = codex
    shared = lionagi_home / "model-lists"
    checked = lionagi_home / "model-lists.checked"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    real = availability._private_directory

    def check_then_replace(info):
        private = real(info)
        if not checked.exists():
            shared.rename(checked)
            shared.symlink_to(elsewhere)
        return private

    monkeypatch.setattr(availability, "_private_directory", check_then_replace)
    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert answer.availability == "available"
    assert _calls(home) == 1
    assert list(elsewhere.iterdir()) == []
    record = _record(lionagi_home, home)
    assert sorted(p.name for p in checked.iterdir()) == sorted(
        [record.name, record.with_suffix(".lock").name]
    )


def test_a_reason_longer_than_the_bound_is_shared_cut_to_it(tmp_path):
    record = tmp_path / "record.json"
    now = time.time()
    longest = availability._RECORD_REASON_MAX_CHARS
    listing = availability._Listing(now, reason="r" * (longest + 500))

    availability._write_shared_listing(record, "/home", listing)
    shared = availability._read_shared_listing(record, "/home", now)

    assert shared is not None
    assert shared.reason == "r" * longest


def test_a_shared_reason_is_bounded(codex, lionagi_home):
    _cli, home = codex
    longest = "r" * availability._RECORD_REASON_MAX_CHARS
    _plant(lionagi_home, home, slugs=None, reason=longest)
    kept = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))
    assert kept.availability == "unknown"
    assert kept.reason.startswith(longest + " (the answer of a check made")
    assert _calls(home) == 0

    _plant(lionagi_home, home, slugs=None, reason=longest + "r")
    listed = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))
    assert listed.availability == "available"
    assert _calls(home) == 1


def test_without_fcntl_the_check_lists_on_its_own(codex, lionagi_home, monkeypatch):
    _cli, home = codex
    monkeypatch.setitem(sys.modules, "fcntl", None)

    first = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))
    second = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert [first.availability, second.availability] == ["available", "available"]
    assert _calls(home) == 2
    assert not (lionagi_home / "model-lists").exists()


def test_where_a_file_cannot_be_opened_relative_to_a_directory_the_check_lists_on_its_own(
    codex, lionagi_home, monkeypatch
):
    _cli, home = codex
    monkeypatch.setattr(availability, "_SHARE_THROUGH_DESCRIPTOR", False)

    first = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))
    second = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert [first.availability, second.availability] == ["available", "available"]
    assert _calls(home) == 2
    assert not (lionagi_home / "model-lists").exists()


# A config read that fails in a way the module does not name leaves the run unverified.


def test_a_home_config_read_that_raises_another_error_is_unknown(codex, monkeypatch):
    _cli, home = codex

    def broken(path):
        raise KeyError("surprise")

    monkeypatch.setattr(codex_profile, "_read_codex_config", broken)
    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert answer.availability == "unknown"
    assert "KeyError while its config was read" in answer.reason
    assert _calls(home) == 0


def test_override_layers_that_raise_another_error_are_unknown(codex, monkeypatch):
    _cli, home = codex

    def broken(namespace):
        raise TypeError("surprise")

    monkeypatch.setattr(codex_mod, "_command_line_layers", broken)
    answer = asyncio.run(
        check_model_availability(
            "codex",
            "gpt-listed",
            env=_env(home),
            codex_request={"config_overrides": {"model_provider": "openai"}},
        )
    )

    assert answer.availability == "unknown"
    assert "TypeError while its config was read" in answer.reason
    assert _calls(home) == 0
