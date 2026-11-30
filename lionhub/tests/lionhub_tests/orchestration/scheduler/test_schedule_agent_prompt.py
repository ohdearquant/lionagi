# SPDX-License-Identifier: Apache-2.0
"""An agent schedule passes its prompt to the launched agent as the task, so the service
refuses to create one without a prompt or to edit one into that state, and still lets a
stored row without one be paused, renamed or removed."""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="studio extra not installed")

from tests._schedule_write_stubs import _create_data, _existing, _run_create, _run_update

_MESSAGE = "action_prompt is required and must not be empty for action_kind='agent'"
_EMPTY = [pytest.param("", id="empty"), pytest.param("  \n\t", id="blank")]


def test_create_refuses_an_agent_schedule_with_no_prompt_field():
    data = _create_data()
    del data["action_prompt"]
    store, error = _run_create(data)
    assert str(error) == _MESSAGE
    store.create_schedule.assert_not_called()


@pytest.mark.parametrize("prompt", [None, *_EMPTY])
def test_create_refuses_an_agent_schedule_with_an_empty_prompt(prompt):
    store, error = _run_create(_create_data(action_prompt=prompt))
    assert str(error) == _MESSAGE
    store.create_schedule.assert_not_called()


def test_create_accepts_an_agent_schedule_with_a_prompt():
    store, error = _run_create(_create_data(action_prompt="Summarize the day's notes."))
    assert error is None
    store.create_schedule.assert_awaited_once()


def test_create_accepts_a_kind_that_sends_no_prompt_without_one():
    data = _create_data(action_kind="play", action_playbook="triage")
    del data["action_prompt"]
    store, error = _run_create(data)
    assert error is None
    store.create_schedule.assert_awaited_once()


@pytest.mark.parametrize("prompt", _EMPTY)
def test_update_refuses_emptying_an_agent_schedule_prompt(prompt):
    store, error = _run_update({"action_prompt": prompt}, existing=_existing(action_prompt="ping"))
    assert str(error) == _MESSAGE
    store.update_schedule.assert_not_called()


def test_update_refuses_changing_a_prompt_less_row_to_the_agent_kind():
    stored = _existing(action_kind="command", action_command="echo")
    store, error = _run_update({"action_kind": "agent"}, existing=stored)
    assert str(error) == _MESSAGE
    store.update_schedule.assert_not_called()


def test_update_accepts_a_kind_change_to_agent_that_sets_a_prompt():
    stored = _existing(action_kind="command", action_command="echo")
    store, error = _run_update({"action_kind": "agent", "action_prompt": "ping"}, existing=stored)
    assert error is None
    store.update_schedule.assert_awaited_once_with(
        "sid-chain-1", action_kind="agent", action_prompt="ping"
    )


@pytest.mark.parametrize(
    "fields",
    [{"description": "paused while the source is down"}, {"name": "renamed"}],
    ids=["description", "name"],
)
def test_update_leaves_a_stored_agent_row_without_a_prompt_editable(fields):
    stored = _existing()
    assert not stored.get("action_prompt")
    store, error = _run_update(fields, existing=stored)
    assert error is None
    store.update_schedule.assert_awaited_once_with("sid-chain-1", **fields)


def test_update_accepts_giving_a_stored_agent_row_its_prompt():
    store, error = _run_update({"action_prompt": "ping"}, existing=_existing())
    assert error is None
    store.update_schedule.assert_awaited_once_with("sid-chain-1", action_prompt="ping")
