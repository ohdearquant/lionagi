# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""One codex listing per home at a time, and its answer shared for a stated interval.

Checks of the same codex home that start together run ``codex debug models`` once; the checks
after it within ``_SHARED_INTERVAL`` seconds reuse its answer and say how old it is. Only a
record holding a list fetched during its own check can refuse a model.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import subprocess
import sys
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
    name = hashlib.sha256(str(home.resolve()).encode()).hexdigest()
    return lionagi_home / "model-lists" / f"{name}.json"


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
    record.parent.mkdir(parents=True)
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

    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert _calls(home) == 1
    assert answer.availability == "available"
    assert answer.reason == "the account's model list names it"


def test_a_record_of_the_interval_is_used_without_listing(codex, lionagi_home):
    _cli, home = codex
    record = _record(lionagi_home, home)
    record.parent.mkdir(parents=True)
    record.write_text(
        json.dumps(
            {
                "version": 1,
                "home": str(home.resolve()),
                "finished": time.time() - 30,
                "slugs": ["gpt-other"],
                "reason": None,
            }
        )
    )

    answer = asyncio.run(check_model_availability("codex", "gpt-listed", env=_env(home)))

    assert _calls(home) == 0
    assert answer.availability == "unavailable"
    assert "fetched 30s earlier by another run's check" in answer.reason


def test_a_check_that_cannot_get_the_lock_in_time_answers_unknown(codex, lionagi_home, monkeypatch):
    _cli, home = codex
    monkeypatch.setattr(availability, "_LISTING_TIMEOUT", 0.2)
    monkeypatch.setattr(availability, "_LOCK_GRACE", 0.1)
    lock = _record(lionagi_home, home).with_suffix(".lock")
    lock.parent.mkdir(parents=True)
    with open(lock, "w") as held:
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
