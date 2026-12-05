# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Runtime-only request fields used by the Claude Code, Codex and Antigravity CLI adapters."""

from collections.abc import Awaitable, Callable, Mapping
from typing import Annotated

from pydantic import BeforeValidator, Field
from pydantic.json_schema import SkipJsonSchema

from lionhub.providers._cli_subprocess import (
    SpawnedProcess,
    env_as_the_spawn_encodes_it,
    raise_if_env_is_not_a_string_map,
    reveal_redacted,
)


def _child_environment(value):
    """Unwrap and validate the caller's replacement environment without printing its values."""
    value = reveal_redacted(value)
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise TypeError(f"env must be a mapping of strings to strings, got {type(value).__name__}")
    # Validate the same plain copy the child receives, with strings encoded as at spawn.
    environment = dict(value)
    raise_if_env_is_not_a_string_map(environment)
    return env_as_the_spawn_encodes_it(environment)


def _spawn_callback(value):
    """A TypeError names only the rejected type. A callable keeps its receiver and identity."""
    value = reveal_redacted(value)
    if value is None or callable(value):
        return value
    raise TypeError(f"on_spawn must be callable, got {type(value).__name__}")


ChildEnvironment = Annotated[
    SkipJsonSchema[dict[str, str] | None],
    BeforeValidator(_child_environment),
    Field(
        exclude=True,
        repr=False,
        description=(
            "Complete environment for the CLI process. None inherits this "
            "process's environment; a mapping REPLACES it wholesale, so a "
            "caller setting one variable supplies the rest itself."
        ),
    ),
]

SpawnCallback = Annotated[
    SkipJsonSchema[Callable[[SpawnedProcess], None | Awaitable[None]] | None],
    BeforeValidator(_spawn_callback),
    Field(
        exclude=True,
        repr=False,
        description=(
            "Called once with a SpawnedProcess as soon as the CLI process "
            "exists, for a caller that must record the identity of a process "
            "it did not spawn itself. May be a coroutine function."
        ),
    ),
]

SecretFillSkip = Annotated[
    SkipJsonSchema[frozenset[str]],
    Field(
        exclude=True,
        repr=False,
        description=(
            "Environment variable names the configured secret lookup must not "
            "fill into this CLI process, in addition to the routed account key "
            "names. Names only, never values. Empty leaves the lookup's fill "
            "exactly as it is."
        ),
    ),
]
