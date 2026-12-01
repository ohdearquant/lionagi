# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""CLI command preparation runs off the event loop and classifies callback refusals."""

from __future__ import annotations

import asyncio
import sys
import threading
from contextlib import aclosing

import pytest

from lionagi._errors import (
    CLIInputRefusedError,
    ConfigurationError,
    ContainmentRefusedError,
    InputTokenCapError,
    _EmptyMcpArgvError,
    _ExclusiveMcpSelectionError,
)
from lionagi._provider_errors import NestedAgentRefusedError
from lionhub._request_refusals import (
    _CLI_EXACT_ERRORS,
    _CLI_REGISTERED_BASES,
    _cli_preparation_error_type,
)
from lionhub.agent.factory import _AgentSettingError

_REGISTERED_CASES = (
    _ExclusiveMcpSelectionError,
    ContainmentRefusedError,
    CLIInputRefusedError,
    InputTokenCapError,
    NestedAgentRefusedError,
    _AgentSettingError,
)


@pytest.mark.parametrize("registered_base", _REGISTERED_CASES)
def test_cli_preparation_restores_registered_base(registered_base):
    class DerivedRefusal(registered_base):
        pass

    assert _cli_preparation_error_type(DerivedRefusal) is registered_base


def test_cli_preparation_registered_bases_and_precedence():
    assert _CLI_REGISTERED_BASES == _REGISTERED_CASES

    class OverlappingRefusal(CLIInputRefusedError, _ExclusiveMcpSelectionError):
        pass

    assert _cli_preparation_error_type(OverlappingRefusal) is _ExclusiveMcpSelectionError


_EXACT_CASES = (ConfigurationError, _EmptyMcpArgvError, TypeError, ValueError)


def test_cli_preparation_exact_class_membership():
    assert _CLI_EXACT_ERRORS == _EXACT_CASES


@pytest.mark.parametrize("error_type", _EXACT_CASES)
def test_cli_preparation_keeps_exact_class(error_type):
    assert _cli_preparation_error_type(error_type) is error_type


def test_cli_preparation_fallback_includes_empty_selection_subclasses():
    class DerivedConfigurationError(ConfigurationError):
        pass

    class DerivedEmptySelection(_EmptyMcpArgvError):
        pass

    class OverlappingEmptySelection(CLIInputRefusedError, _EmptyMcpArgvError):
        pass

    for error_type in (
        KeyError,
        DerivedConfigurationError,
        DerivedEmptySelection,
        OverlappingEmptySelection,
    ):
        assert _cli_preparation_error_type(error_type) is RuntimeError


@pytest.mark.asyncio(loop_scope="function")
async def test_the_spawn_time_command_line_is_rendered_off_the_event_loop(monkeypatch):
    from lionhub.providers import _cli_subprocess as cli

    started = threading.Event()
    freed = threading.Event()
    released = []

    class Lease:
        slots = []

        def release(self):
            released.append(True)

    async def admit(**kwargs):
        return Lease()

    async def fill(env):
        return env, frozenset()

    async def spawn(*args, **kwargs):
        raise AssertionError("a refused request started a subprocess")

    def prepare(_env):
        started.set()
        # Set by a task on the event loop, which runs only while the loop is free.
        if not freed.wait(5):
            raise CLIInputRefusedError("the event loop was held while the command line rendered")
        raise CLIInputRefusedError("rendered while the event loop ran")

    async def free_once_started():
        while not started.is_set():
            await asyncio.sleep(0.01)
        freed.set()

    monkeypatch.setattr(cli, "admit_subagent", admit)
    monkeypatch.setattr(cli, "fill_declared_secrets_and_names", fill)
    monkeypatch.setattr(cli, "refuse_nested_agent", lambda _engine: None)
    monkeypatch.setattr(cli.asyncio, "create_subprocess_exec", spawn)

    helper = asyncio.create_task(free_once_started())
    stream = cli.ndjson_from_cli([sys.executable], env={}, _prepare_argv=prepare)
    with pytest.raises(CLIInputRefusedError, match="rendered while the event loop ran"):
        async with aclosing(stream):
            async for _ in stream:
                pass
    await helper
    # Refused before any spawn was attempted, so the slot is given back once.
    assert released == [True]
