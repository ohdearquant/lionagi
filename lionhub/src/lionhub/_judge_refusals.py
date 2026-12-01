# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Deterministic request refusals shared by CLI preparation and the engine judge."""

from lionagi._errors import (
    CLIInputRefusedError,
    ConfigurationError,
    ContainmentRefusedError,
    InputTokenCapError,
)
from lionagi._provider_errors import NestedAgentRefusedError


class _AgentSettingError(ConfigurationError):
    """The resolved agent or model cannot carry a requested setting."""

    __slots__ = ()


_JUDGE_REFUSALS = (
    CLIInputRefusedError,
    InputTokenCapError,
    NestedAgentRefusedError,
    _AgentSettingError,
)
_GATED_REFUSALS = (ContainmentRefusedError, *_JUDGE_REFUSALS)
