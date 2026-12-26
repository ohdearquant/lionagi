# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Name-only credential metadata and environments for coding commands."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from types import UnionType
from typing import Annotated, ForwardRef, Union, get_args, get_origin

from lionagi.ln import _env

__all__ = (
    "credential_env_names",
    "normalize_command_env_allowlist",
    "scrub_command_env",
    "unlisted_credential_names",
    "withhold_studio_credentials",
    "without_reserved_variables",
)

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_EXPLICIT_AUTH_NAMES = frozenset({_env._GITHUB_TOKEN_NAME, "LIONAGI_STUDIO_AUTH_TOKEN"})
_SHELL_STARTUP_NAMES = frozenset({"BASH_ENV", "ENV"})

#: The Studio daemon's bearer, and the prefix of every remote Studio's token variable. With
#: either, a child could ask a daemon to launch further runs, here or on another machine.
_STUDIO_TOKEN_ENV = "LIONAGI_STUDIO_AUTH_TOKEN"  # noqa: S105 — a variable name, not a value
_REMOTE_STUDIO_ENV_PREFIX = "LIONAGI_REMOTE_"


def withhold_studio_credentials(env: dict[str, str]) -> dict[str, str]:
    """Remove the Studio credential variables from *env* in place and return what was removed.

    The daemon's bearer and every ``LIONAGI_REMOTE_*`` variable are removed, so the child is not
    handed a credential for a daemon's write routes. This closes inheritance only: it is no
    boundary against a child running as the same user, which can read what that user can.
    Names compare without regard to case, as :func:`scrub_command_env` compares them.
    """
    withheld = {
        name: value
        for name, value in env.items()
        if name.upper() == _STUDIO_TOKEN_ENV or name.upper().startswith(_REMOTE_STUDIO_ENV_PREFIX)
    }
    for name in withheld:
        del env[name]
    return withheld


def without_reserved_variables(env: Mapping[str, str]) -> dict[str, str]:
    """Copy *env* without the variables a scheduled command never receives.

    These are the state-store settings and the Studio credentials. A command is an arbitrary
    program, often run by another interpreter with its own lionagi, so it is handed neither the
    daemon's store nor a token for the daemon's write routes. No schedule can list them.
    """
    from lionagi.ln._proc import env_without_state_db_url

    kept = env_without_state_db_url(env)
    withhold_studio_credentials(kept)
    return kept


def _literal_names(names: Iterable[str], *, label: str) -> tuple[str, ...]:
    if isinstance(names, (str, bytes, Mapping)) or not isinstance(names, Iterable):
        raise TypeError(f"{label} must contain literal environment variable names")
    result: dict[str, None] = {}
    for name in names:
        if not isinstance(name, str) or _ENV_NAME.fullmatch(name) is None:
            raise ValueError(f"{label} must contain portable literal environment variable names")
        result[name] = None
    return tuple(result)


def normalize_command_env_allowlist(names: Sequence[str]) -> tuple[str, ...]:
    """Validate operator-owned names without changing spelling or displaying values."""
    if not isinstance(names, Sequence):
        raise TypeError("command_env_allowlist must be a sequence of literal variable names")
    return _literal_names(names, label="command_env_allowlist")


def _is_secret_annotation(annotation: object, secret_type: type) -> bool:
    if isinstance(annotation, (str, ForwardRef)):
        raise ValueError("settings field annotations must already be resolved")
    origin = get_origin(annotation)
    if origin is Annotated:
        return _is_secret_annotation(get_args(annotation)[0], secret_type)
    if origin in (Union, UnionType):
        # Visit every member so an unresolved annotation is never silently ignored.
        members = [_is_secret_annotation(item, secret_type) for item in get_args(annotation)]
        return any(members)
    return isinstance(annotation, type) and issubclass(annotation, secret_type)


def credential_env_names(
    *,
    settings_type: type,
    provider_env_names: Iterable[str] = (),
    account_env_names: Iterable[str] = (),
    lookup_names: Iterable[str] = (),
    mcp_auth_env_names: Iterable[str] = (),
    active_reference_names: Iterable[str] = (),
) -> frozenset[str]:
    """Union declared names without constructing settings or resolving any credential.

    Callers supply provider, account, global lookup and selected MCP metadata.
    Secret settings fields must use resolved scalar, nullable or Annotated
    SecretStr annotations and ordinary unprefixed, unaliased environment names.
    """
    from pydantic import SecretStr

    if not isinstance(settings_type, type):
        raise TypeError("settings_type must be an existing settings class")
    fields = getattr(settings_type, "model_fields", None)
    config = getattr(settings_type, "model_config", {})
    if not isinstance(fields, Mapping) or not isinstance(config, Mapping):
        raise TypeError("settings_type must expose resolved field and configuration metadata")
    if config.get("env_prefix", "") not in (None, ""):
        raise ValueError("prefixed settings credential names require explicit metadata support")

    names = set(_EXPLICIT_AUTH_NAMES)
    for field_name, field in fields.items():
        if not _is_secret_annotation(field.annotation, SecretStr):
            continue
        if any(
            getattr(field, attribute, None) is not None
            for attribute in ("alias", "validation_alias", "serialization_alias")
        ):
            raise ValueError("aliased settings credential names require explicit metadata support")
        names.update(_literal_names((field_name,), label="settings credential names"))

    for supplied in (
        provider_env_names,
        account_env_names,
        lookup_names,
        mcp_auth_env_names,
        active_reference_names,
    ):
        names.update(_literal_names(supplied, label="credential metadata"))
    return frozenset(name.upper() for name in names)


def unlisted_credential_names(
    env: Mapping[str, str], *, declared_names: Iterable[str], listed: Iterable[str] = ()
) -> tuple[str, ...]:
    """The names in *env* that hold a credential and that *listed* does not name, sorted.

    A credential is what :func:`scrub_command_env` removes from a coding command: a declared name,
    a third-party token name or a name matching the shared sensitive-name patterns, compared
    without regard to case. *listed* matches only the exact name. The shell startup names that
    function also removes hold no credential and are left out.
    """
    declared = frozenset(
        name.upper() for name in _literal_names(declared_names, label="credential metadata")
    )
    kept = _env._scrub_env(
        env, denied=declared | _env._THIRD_PARTY_TOKEN_NAMES, granted=frozenset(listed)
    )
    return tuple(sorted(name for name in env if name not in kept))


def scrub_command_env(
    parent_env: Mapping[str, str],
    *,
    declared_names: Iterable[str],
    command_env_allowlist: Sequence[str] = (),
) -> dict[str, str]:
    """Copy a supplied environment with default denial and exact operator grants.

    Removal matches declarations, third-party tokens, shared sensitive-name
    patterns and shell startup names without regard to case. Grants match only
    the exact input key. The state-store URL and migration opt-in stay excluded
    even when explicitly granted.
    """
    from lionagi.ln._proc import env_without_state_db_url

    if not isinstance(parent_env, Mapping):
        raise TypeError("parent_env must be an environment mapping")
    declared = frozenset(
        name.upper() for name in _literal_names(declared_names, label="credential metadata")
    )
    allowed = normalize_command_env_allowlist(command_env_allowlist)
    denied = declared | _SHELL_STARTUP_NAMES | _env._THIRD_PARTY_TOKEN_NAMES
    result = _env._scrub_env(parent_env, denied=denied, granted=allowed)
    return env_without_state_db_url(result)
