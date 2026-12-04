# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Deterministic request refusals shared by CLI preparation and the engine judge."""

from lionagi._errors import (
    CLIInputRefusedError,
    ConfigurationError,
    ContainmentRefusedError,
    InputTokenCapError,
    _EmptyMcpArgvError,
    _ExclusiveMcpSelectionError,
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
_CLI_REGISTERED_BASES = (_ExclusiveMcpSelectionError, *_GATED_REFUSALS)
_CLI_EXACT_ERRORS = (ConfigurationError, _EmptyMcpArgvError, TypeError, ValueError)


def _cli_preparation_error_type(error_type: type[Exception]) -> type[Exception]:
    """Select the exception class reconstructed from the redacted CLI diagnostic."""
    # The final-argv refusal is exact-only, even when a subclass has another registered base.
    if not issubclass(error_type, _EmptyMcpArgvError):
        for kind in _CLI_REGISTERED_BASES:
            if issubclass(error_type, kind):
                return kind
    return error_type if error_type in _CLI_EXACT_ERRORS else RuntimeError
