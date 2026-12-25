# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""What the ``child_env`` allow-list would do to each kind of launch, without starting one.

The answer is the launch's own (``judge_child_env``), whichever mode is set. It holds variable names
and never a value, runs no secret lookup and reads no account's credential.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from lionagi._errors import ConfigurationError
from lionhub.providers._child_environment import (
    LaunchStop,
    Login,
    select_codex_login,
    select_pi_login,
    take_inherited_names,
    with_child_values,
)

__all__ = ()

PROVIDERS = ("antigravity", "claude_code", "codex", "pi")
#: Stands for a value that is looked up or read only at a launch.
_PENDING = "set-at-launch"


@dataclass(frozen=True)
class LaunchPreview:
    """One kind of launch under ``allow-list``."""

    provider: str
    launch: str
    login: tuple[str, ...]
    """The variables it signs in with; empty for a login the program stored."""
    left_out: dict[str, str]
    """Each set name the child would no longer be handed, with the reason."""
    withheld: tuple[str, ...]
    """The set names no child is handed in either mode."""
    stops: tuple[LaunchStop, ...]


@dataclass(frozen=True)
class _Launch:
    name: str
    env: Mapping[str, str]
    select_login: Callable[[Mapping[str, str]], Login]
    auth_env: Any
    skip: frozenset[str] = frozenset()
    """The names the secret lookup does not fill for this launch."""
    filled: bool = True
    """Whether the secret lookup fills this launch at all; it does not fill a session."""


def preview_child_env(provider: str) -> tuple[LaunchPreview, ...]:
    """Every kind of launch of *provider* from this process: ordinary, interactive where lionagi
    starts sessions of it, and with each named account.

    Raises:
        ConfigurationError: a settings file or the accounts directory cannot be read.
    """
    from lionagi.service.accounts._secret_resolution import (
        _routed_account_key_names,
        resolve_secret_lookup_config,
    )
    from lionhub.agent._child_env_settings import resolve_child_env

    lookup = resolve_secret_lookup_config().lookup
    declared = () if lookup is None else lookup.names
    passed = resolve_child_env(declared=declared).passed
    routed = _routed_account_key_names()
    return tuple(
        _preview(provider, launch, passed, declared, routed) for launch in _launches(provider)
    )


def _preview(
    provider: str,
    launch: _Launch,
    passed: frozenset[str],
    declared: Iterable[str],
    routed: frozenset[str],
) -> LaunchPreview:
    from lionhub.providers._cli_subprocess import judge_child_env, withheld_today
    from lionhub.providers._subagent_admission import without_account_names

    source = without_account_names(launch.env)
    inherited = take_inherited_names(source) or frozenset()
    if launch.filled:
        for name in declared:
            if name not in routed | launch.skip and not source.get(name):
                source[name] = _PENDING
    withheld = withheld_today(source, launch.auth_env, declared)
    try:
        login, result = judge_child_env(
            source, inherited, launch.select_login, passed=passed, declared=declared
        )
    except ConfigurationError as exc:
        stop = LaunchStop((), str(exc))
        return LaunchPreview(provider, launch.name, (), {}, tuple(sorted(withheld)), (stop,))
    return LaunchPreview(
        provider,
        launch.name,
        tuple(sorted(name for name in login.selected if (source | login.carried).get(name))),
        {name: why for name, why in sorted(result.left_out.items()) if name not in withheld},
        tuple(sorted(withheld)),
        result.stops,
    )


def _launches(provider: str) -> Iterator[_Launch]:
    if provider == "antigravity":
        from lionhub.providers._cli_subprocess import GEMINI_AUTH_ENV
        from lionhub.providers.google.gemini_code import _agy_login

        yield _Launch("ordinary", with_child_values(None), _agy_login, GEMINI_AUTH_ENV)
    elif provider == "pi":
        yield from _pi_launches()
    elif provider == "claude_code":
        yield from _claude_launches()
    elif provider == "codex":
        yield from _codex_launches()
    else:
        raise ConfigurationError(f"no child_env preview for {provider!r}: {', '.join(PROVIDERS)}")


def _pi_launches() -> Iterator[_Launch]:
    """One for each model provider whose key is set, or for the default one."""
    from lionhub.providers.pi.cli import PiCodeRequest

    keys = {
        name: PiCodeRequest(prompt="-", provider=name).auth_env_name()
        for name in PiCodeRequest._PI_ENV_KEY_MAP.default
    }
    names = [name for name, key in keys.items() if os.environ.get(key)] or ["google"]
    for name in names:
        yield _Launch(
            f"ordinary, model provider {name}",
            with_child_values(None),
            lambda _env, key=keys[name]: select_pi_login(key),
            frozenset({keys[name]}),
        )


def _claude_launches() -> Iterator[_Launch]:
    from lionhub.agent.child_sandbox import _child_setting_sources, resolve_child_sandbox
    from lionhub.providers._cli_subprocess import claude_code_auth_env
    from lionhub.providers.anthropic._child_env import ClaudeLaunch, setting_sources

    confined = resolve_child_sandbox(None).enabled
    sources = setting_sources(_child_setting_sources(None) if confined else None)
    cwd = Path.cwd()
    ordinary = ClaudeLaunch(cwd, sources=sources)
    yield _Launch("ordinary", with_child_values(None), ordinary.login, claude_code_auth_env)
    session = ClaudeLaunch(cwd, interactive=True)
    yield _Launch(
        "interactive", with_child_values(None), session.login, claude_code_auth_env, filled=False
    )
    for name, env, skip in _account_envs("claude_code"):
        launch = ClaudeLaunch(cwd, account=True, sources=sources)
        yield _Launch(name, env, launch.login, claude_code_auth_env, skip)


def _codex_launches() -> Iterator[_Launch]:
    from lionhub.providers.openai.codex import (
        _codex_home_auth_env,
        _codex_session_login,
        _selected_env_key,
    )

    def ordinary(env: Mapping[str, str]) -> Login:
        return select_codex_login(env, env_key=_selected_env_key([], env))

    yield _Launch("ordinary", with_child_values(None), ordinary, _codex_home_auth_env)
    session = partial(_codex_session_login, account=False)
    yield _Launch(
        "interactive", with_child_values(None), session, _codex_home_auth_env, filled=False
    )
    for name, env, skip in _account_envs("codex"):
        login = partial(select_codex_login, account=True)
        yield _Launch(name, env, login, _codex_home_auth_env, skip)


def _account_envs(provider: str) -> Iterator[tuple[str, dict[str, str], frozenset[str]]]:
    from lionhub.agent.subscription_accounts import account_child_env, list_accounts

    accounts, _ = list_accounts()
    for account in accounts:
        if account.provider == provider:
            env, skip = account_child_env(account, token=_PENDING)
            yield f"account {account.name}", env, skip
