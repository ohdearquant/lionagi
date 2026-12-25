# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Which variables of a launching environment a CLI child agent inherits.

The names are the table in ADR-0041 Amendment 20, where each has its source. Everything here is a
function of the mapping it is given: nothing reads this process's environment or a settings file,
and nothing raises for a launch that must not start. The result carries the reasons instead, so a
preview and a launch read the same answer.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from lionagi._errors import ConfigurationError

__all__ = (
    "Inherited",
    "LaunchStop",
    "Login",
    "inherit",
    "select_antigravity_login",
    "select_claude_code_login",
    "select_codex_login",
    "select_pi_login",
)

_PROXY_NAMES = frozenset(
    {"HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"}
)
_INDEX_NAMES = frozenset(
    "GOPROXY UV_DEFAULT_INDEX UV_INDEX UV_INDEX_URL UV_EXTRA_INDEX_URL PIP_INDEX_URL "
    "PIP_EXTRA_INDEX_URL".split()
)

#: Rows that name no provider: every child is handed these.
_COMMON_NAMES = (
    frozenset(
        "HOME PATH SHELL TMPDIR LOGNAME TERM TZ USER "
        "LANG LC_ALL LC_COLLATE LC_CTYPE LC_MESSAGES LC_MONETARY LC_NUMERIC LC_TIME "
        "XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_RUNTIME_DIR "
        "XDG_CONFIG_DIRS XDG_DATA_DIRS "
        "NO_PROXY no_proxy SSL_CERT_FILE SSL_CERT_DIR CURL_CA_BUNDLE REQUESTS_CA_BUNDLE "
        "NODE_EXTRA_CA_CERTS NODE_USE_ENV_PROXY "
        "CARGO_HOME CARGO_TARGET_DIR CARGO_BUILD_TARGET CARGO_INCREMENTAL CARGO_NET_OFFLINE "
        "RUSTC RUSTC_WRAPPER RUSTFLAGS RUSTUP_HOME RUSTUP_TOOLCHAIN "
        "CC CXX CFLAGS CXXFLAGS LDFLAGS CMAKE_BUILD_TYPE CMAKE_GENERATOR CMAKE_TOOLCHAIN_FILE "
        "CMAKE_PREFIX_PATH MACOSX_DEPLOYMENT_TARGET DEVELOPER_DIR SDKROOT TOOLCHAINS "
        "GOPATH GOROOT GOOS GOARCH GOFLAGS GOCACHE GOMODCACHE GOTOOLCHAIN CGO_ENABLED "
        "JAVA_HOME JAVA_OPTS GRADLE_USER_HOME GRADLE_OPTS "
        "PYTHONPATH PYTHONUTF8 PYTHONIOENCODING "
        "VIRTUAL_ENV CONDA_PREFIX UV_CACHE_DIR UV_PROJECT_ENVIRONMENT UV_PYTHON "
        "LIONAGI_HOME LIONAGI_LOGINS_DIR LIONAGI_MCP_JOB_RUN_ID LIONAGI_DIR_TRUST_GATE "
        "LIONAGI_PROJECT_SEARCH_ROOT "
        "LIONAGI_HOOKS_DISPATCHING LIONAGI_SUBAGENT_ADMIT_WAIT_SECONDS "
        "LIONAGI_MAX_SUBAGENTS LIONAGI_MAX_SUBAGENTS_HEAVY LIONAGI_MAX_SUBAGENTS_CLAUDE "
        "LIONAGI_MAX_SUBAGENTS_CODEX LIONAGI_MAX_SUBAGENTS_GEMINI LIONAGI_MAX_SUBAGENTS_PI".split()
    )
    | _PROXY_NAMES
    | _INDEX_NAMES
)

_CLAUDE_NAMES = frozenset({"CLAUDE_CONFIG_DIR", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL"})
#: The sign-in variables of Claude Code without a cloud backend, first match wins. A group signs
#: in together.
_CLAUDE_LOGIN_ORDER = (
    ("ANTHROPIC_AUTH_TOKEN",),
    ("ANTHROPIC_API_KEY",),
    ("CLAUDE_CODE_OAUTH_TOKEN",),
    ("ANTHROPIC_PROFILE",),
    ("ANTHROPIC_FEDERATION_RULE_ID", "ANTHROPIC_ORGANIZATION_ID", "ANTHROPIC_IDENTITY_TOKEN_FILE"),
)
_CLAUDE_LOGIN_NAMES = frozenset(name for group in _CLAUDE_LOGIN_ORDER for name in group)
#: Sign-in choices Claude Code reads that the list does not cover.
_CLAUDE_UNCOVERED_SWITCHES = (
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
    "CLAUDE_CODE_USE_GATEWAY",
    "CLAUDE_CODE_USE_MANTLE",
)
_CLAUDE_UNCOVERED_CREDENTIALS = (
    "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
    "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    "CLAUDE_CODE_SESSION_ACCESS_TOKEN",
)


@dataclass(frozen=True)
class _Backend:
    names: frozenset[str]
    logins: tuple[tuple[str, ...], ...]
    """Alternative sign-ins, first match wins."""
    prefix: str
    """The cloud's own prefix: its library may choose an identity by any such name."""
    ignored: frozenset[str] = frozenset()
    """Names under the prefix that only another program reads."""


_CLAUDE_BACKENDS = {
    "CLAUDE_CODE_USE_BEDROCK": _Backend(
        frozenset(
            {"AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE", "ANTHROPIC_BEDROCK_BASE_URL"}
        ),
        (
            ("AWS_BEARER_TOKEN_BEDROCK",),
            ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"),
        ),
        "AWS_",
    ),
    "CLAUDE_CODE_USE_VERTEX": _Backend(
        frozenset(
            "CLOUD_ML_REGION ANTHROPIC_VERTEX_PROJECT_ID ANTHROPIC_VERTEX_BASE_URL "
            "GOOGLE_CLOUD_PROJECT GCLOUD_PROJECT GOOGLE_CLOUD_QUOTA_PROJECT".split()
        ),
        (("GOOGLE_APPLICATION_CREDENTIALS",),),
        "GOOGLE_",
        frozenset(
            "GOOGLE_API_KEY GOOGLE_GENAI_USE_VERTEXAI GOOGLE_GENAI_USE_GCA "
            "GOOGLE_GENAI_API_VERSION GOOGLE_GEMINI_BASE_URL GOOGLE_VERTEX_BASE_URL".split()
        ),
    ),
    "CLAUDE_CODE_USE_FOUNDRY": _Backend(
        frozenset({"ANTHROPIC_FOUNDRY_RESOURCE", "ANTHROPIC_FOUNDRY_BASE_URL"}),
        (("ANTHROPIC_FOUNDRY_AUTH_TOKEN",), ("ANTHROPIC_FOUNDRY_API_KEY",)),
        "AZURE_",
    ),
}

_SECOND_LOGIN = "child_env.pass does not add a second login to a child"

_CODEX_NAMES = frozenset({"CODEX_HOME"})
_CODEX_LOGIN_ORDER = ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN")


#: Carries, inside a child's environment while it is being built, which names were copied from the
#: launching process. The spawn takes it out, so no child is handed it.
_INHERITED_NAMES_ENV = "LIONAGI_CHILD_ENV_INHERITED"


def with_child_values(
    env: Mapping[str, str] | None, values: Mapping[str, str] | None = None
) -> dict[str, str]:
    """A copy of *env* with *values* set over it, keeping the record of what was inherited.

    With *env* None the copy is of this process's environment, and every name in it is recorded as
    inherited. A name in *values* was chosen for this child, so it leaves the record. A mapping that
    came without a record gets none: a caller built it, and the list does not apply to it.
    """
    built = dict(os.environ if env is None else env)
    record = built.pop(_INHERITED_NAMES_ENV, None)
    # A record found in this process's own environment is not one lionagi made for this child.
    names = frozenset(built) if env is None else _recorded(record)
    chosen = {k: v for k, v in (values or {}).items() if k != _INHERITED_NAMES_ENV}
    built.update(chosen)
    if names is not None:
        # No variable name holds "=", so it separates them.
        built[_INHERITED_NAMES_ENV] = "=".join(sorted(names - chosen.keys()))
    return built


def take_inherited_names(env: dict[str, str]) -> frozenset[str] | None:
    """Remove the record from *env* and return the names in it, None when there is no record."""
    return _recorded(env.pop(_INHERITED_NAMES_ENV, None))


def chosen_names(env: Mapping[str, str] | None) -> frozenset[str]:
    """The names a caller set for this child, in an *env* that still carries its record."""
    record = None if env is None else _recorded(env.get(_INHERITED_NAMES_ENV))
    if env is None or record is None:
        return frozenset()
    return frozenset(env) - record - {_INHERITED_NAMES_ENV}


def list_applies(env: Mapping[str, str] | None) -> bool:
    """Whether the list can apply to a child handed *env*: not to a mapping a caller built whole."""
    return env is None or _INHERITED_NAMES_ENV in env


def _recorded(record: str | None) -> frozenset[str] | None:
    return None if record is None else frozenset(filter(None, record.split("=")))


@dataclass(frozen=True)
class LaunchStop:
    """Why a launch must not start: the variables, and a sentence. Never a value."""

    names: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class Login:
    """One provider's part of the list for one launch."""

    selected: frozenset[str] = frozenset()
    """The sign-in variables the child is handed; empty when it uses the login it stored."""
    alternatives: frozenset[str] = frozenset()
    """Every other variable this provider could sign in with."""
    names: frozenset[str] = frozenset()
    """The provider's other names."""
    stops: tuple[LaunchStop, ...] = ()
    carried: Mapping[str, str] = field(default_factory=dict, repr=False, hash=False)
    """Values from the operator's own settings for the program, judged as inherited ones."""
    added: Mapping[str, str] = field(default_factory=dict, repr=False, hash=False)
    """Values lionagi sets on the child after the list."""


@dataclass(frozen=True)
class Inherited:
    """What a child inherits, and what was left behind and why, both read-only. ``env`` holds
    values."""

    env: Mapping[str, str]
    left_out: Mapping[str, str]
    """Each set name that does not pass, with the reason."""
    stops: tuple[LaunchStop, ...] = ()

    def __post_init__(self) -> None:
        # Copied, so the caller's own mapping cannot change the answer later.
        object.__setattr__(self, "env", MappingProxyType(dict(self.env)))
        object.__setattr__(self, "left_out", MappingProxyType(dict(self.left_out)))

    def __repr__(self) -> str:
        return f"Inherited(names={sorted(self.env)!r}, stops={self.stops!r})"


def _is_set(source: Mapping[str, str], name: str) -> bool:
    return bool(source.get(name, "").strip())


def _switch(source: Mapping[str, str], name: str) -> bool | None:
    """Whether a Claude Code on/off variable is on, None for a value its documentation gives no
    meaning (https://code.claude.com/docs/en/env-vars). An empty value is off."""
    value = source.get(name, "").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    return False if value in ("", "0", "false", "no", "off") else None


def select_claude_code_login(
    source: Mapping[str, str],
    *,
    account: bool = False,
    interactive: bool = False,
    passed: Iterable[str] = (),
) -> Login:
    """The login a Claude Code child would use, in the program's own order.

    *account* says a named account's token is in *source* and is the login whatever else is set.
    *passed* is the operator's ``child_env.pass``.
    """
    passed = frozenset(passed)
    everything = _CLAUDE_LOGIN_NAMES.union(
        _CLAUDE_BACKENDS, _CLAUDE_UNCOVERED_SWITCHES, _CLAUDE_UNCOVERED_CREDENTIALS
    )
    if account:
        stops = ()
        if _is_set(source, "ANTHROPIC_BASE_URL") and "ANTHROPIC_BASE_URL" not in passed:
            stops = (
                LaunchStop(
                    ("ANTHROPIC_BASE_URL",),
                    "the address was not set for the named account whose login would be sent to it",
                ),
            )
        selected = frozenset({"CLAUDE_CODE_OAUTH_TOKEN"})
        return Login(selected, everything - selected, _CLAUDE_NAMES, stops)

    switches = (*_CLAUDE_BACKENDS, *_CLAUDE_UNCOVERED_SWITCHES)
    unclear = tuple(name for name in switches if _switch(source, name) is None)
    if unclear:
        stop = LaunchStop(unclear, "its value is neither on nor off (use 1 or 0)")
        return Login(frozenset(), everything, _CLAUDE_NAMES, (stop,))

    uncovered = [name for name in _CLAUDE_UNCOVERED_SWITCHES if _switch(source, name)]
    uncovered += [name for name in _CLAUDE_UNCOVERED_CREDENTIALS if _is_set(source, name)]
    refused = tuple(name for name in uncovered if name not in passed)
    if refused:
        stop = LaunchStop(refused, "it selects a login that is not on the list")
        return Login(frozenset(), everything, _CLAUDE_NAMES, (stop,))

    backends = [switch for switch in _CLAUDE_BACKENDS if _switch(source, switch)]
    choices = [*uncovered, *backends]
    if uncovered:
        # Named in pass, so it is the login; any other one that is set makes the choice unclear.
        choices += [name for name in sorted(_CLAUDE_LOGIN_NAMES) if _is_set(source, name)]
    if len(choices) > 1:
        stop = LaunchStop(tuple(choices), "more than one login is selected")
        return Login(frozenset(), everything, _CLAUDE_NAMES, (stop,))
    if uncovered:
        selected = frozenset(uncovered)
        return Login(selected, everything - selected, _CLAUDE_NAMES)
    if backends:
        return _claude_backend_login(source, backends[0], everything, passed)

    present = [
        group for group in _CLAUDE_LOGIN_ORDER if any(_is_set(source, name) for name in group)
    ]
    selected = frozenset(present[0]) if present else frozenset()
    stops = ()
    if interactive and len(present) > 1 and present[0] == ("ANTHROPIC_API_KEY",):
        named = tuple(name for name in present[1] if _is_set(source, name))
        stops = (
            LaunchStop(
                ("ANTHROPIC_API_KEY", *named),
                "an interactive session asks before it uses the API key, so either could be used",
            ),
        )
    return Login(selected, everything - selected, _CLAUDE_NAMES, stops)


def _claude_backend_login(
    source: Mapping[str, str], switch: str, everything: frozenset[str], passed: frozenset[str]
) -> Login:
    backend = _CLAUDE_BACKENDS[switch]
    group = next(
        (group for group in backend.logins if any(_is_set(source, name) for name in group)), ()
    )
    selected = frozenset({switch, *group})
    alternatives = everything.union(*backend.logins) - selected
    names = _CLAUDE_NAMES | backend.names
    unlisted = tuple(
        sorted(
            name
            for name in source
            if name.startswith(backend.prefix)
            and _is_set(source, name)
            and name not in selected | names | backend.ignored | passed
        )
    )
    stops = ()
    if unlisted:
        stops = (LaunchStop(unlisted, "the cloud's own library may choose its identity by it"),)
    return Login(selected, alternatives, names, stops)


def select_codex_login(
    source: Mapping[str, str],
    *,
    env_key: str | None = None,
    account: bool = False,
    interactive: bool = False,
) -> Login:
    """The login a Codex child would use.

    *env_key* is the variable the selected model provider names, which is then the only login.
    *account* says the login is the one stored in the child's ``CODEX_HOME``.
    """
    everything = frozenset({*_CODEX_LOGIN_ORDER, "OPENAI_API_KEY"})
    if account:
        return Login(frozenset(), everything, _CODEX_NAMES)
    if env_key is not None:
        stops = ()
        if not _is_set(source, env_key):
            stops = (LaunchStop((env_key,), "the selected model provider's key is not set"),)
        return Login(frozenset({env_key}), everything - {env_key}, _CODEX_NAMES, stops)
    present = tuple(name for name in _CODEX_LOGIN_ORDER if _is_set(source, name))
    selected = frozenset(present[:1])
    stops = ()
    if interactive and len(present) > 1:
        stops = (LaunchStop(present, "an interactive session could use either"),)
    return Login(selected, everything - selected, _CODEX_NAMES, stops)


def select_antigravity_login(source: Mapping[str, str], *, api_key: bool = False) -> Login:
    """The login an Antigravity CLI child would use.

    *api_key* says the program's own settings file sets ``modelProvider`` to ``gemini``: without
    it the program does not read ``GEMINI_API_KEY``. Otherwise ``AGY_ADC_AUTH`` selects
    application default credentials, and with neither the program uses the login it stored.
    """
    everything = frozenset(
        {"GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH", "GOOGLE_APPLICATION_CREDENTIALS"}
    )
    if api_key:
        selected = frozenset({"GEMINI_API_KEY"})
        names = frozenset({"GOOGLE_GEMINI_BASE_URL"})
        stops = ()
        if not _is_set(source, "GEMINI_API_KEY"):
            stops = (
                LaunchStop(("GEMINI_API_KEY",), "modelProvider selects it, and it is not set"),
            )
        return Login(selected, everything - selected, names, stops)
    adc = source.get("AGY_ADC_AUTH", "").strip()
    if adc not in ("", "true"):  # its documentation gives no other value a meaning
        stop = LaunchStop(("AGY_ADC_AUTH",), "its value is not true (unset it to turn it off)")
        return Login(frozenset(), everything, stops=(stop,))
    if adc:
        selected = frozenset({"AGY_ADC_AUTH", "GOOGLE_APPLICATION_CREDENTIALS"})
        names = frozenset({"GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_CLOUD_LOCATION"})
        return Login(selected, everything - selected, names)
    return Login(frozenset(), everything)


def select_no_login(source: Mapping[str, str]) -> Login:
    """For a command that signs in to nothing, such as a version read: every login stays out."""
    claude = _CLAUDE_LOGIN_NAMES.union(
        _CLAUDE_BACKENDS, _CLAUDE_UNCOVERED_SWITCHES, _CLAUDE_UNCOVERED_CREDENTIALS
    )
    everything = claude.union(
        _CODEX_LOGIN_ORDER,
        {"OPENAI_API_KEY"},
        *(group for backend in _CLAUDE_BACKENDS.values() for group in backend.logins),
    )
    return Login(frozenset(), everything, _CODEX_NAMES | {"CLAUDE_CONFIG_DIR"})


def select_pi_login(key_name: str) -> Login:
    """The login a Pi child would use: the one variable its provider's key is read from."""
    return Login(frozenset({key_name}))


def refuse_stopped_launch(stops: Iterable[LaunchStop]) -> None:
    """Raise ``ConfigurationError`` naming the variables of every stop, never a value."""
    stops = tuple(stops)
    if stops:
        hint = " Unset the variable, or see child_env.pass." if any(s.names for s in stops) else ""
        raise ConfigurationError(
            "child_env mode allow-list stops this launch. "
            + "; ".join(map(stop_words, stops))
            + "."
            + hint
        )


def stop_words(stop: LaunchStop) -> str:
    return f"{', '.join(stop.names)}: {stop.reason}" if stop.names else stop.reason


def _has_user_info(value: str) -> bool:
    """Whether an address in *value* may carry a user name.

    Any ``@`` counts. An address can be one of a list, follow a name (``name=address``) or lack a
    scheme, and a URL parser misses the user name in some of those.
    """
    return "@" in value


def inherit(
    source: Mapping[str, str],
    login: Login,
    *,
    passed: Iterable[str] = (),
    declared: Iterable[str] = (),
) -> Inherited:
    """The listed variables of *source*, with *login*'s own and the operator's ``child_env.pass``.

    *declared* is the secret lookup's names: one passes only as the selected login. An empty value
    is kept, since a program can read it as a setting.
    """
    passed = frozenset(passed)
    # The removal that runs after this compares names without regard to case; so does this.
    secret = {name.upper() for name in declared}
    listed = _COMMON_NAMES | login.names
    env: dict[str, str] = {}
    left_out: dict[str, str] = {}
    stops = list(login.stops)
    for name, value in source.items():
        if name in login.selected:
            env[name] = value
        elif name.upper() in secret:
            left_out[name] = "the secret lookup declares it, and it is not the selected login"
        elif name in login.alternatives:
            left_out[name] = "it is not the selected login"
            if name in passed and value.strip():
                stops.append(LaunchStop((name,), _SECOND_LOGIN))
        elif name in passed:
            env[name] = value
        elif name not in listed:
            left_out[name] = "it is not on the list"
        elif name in _PROXY_NAMES and _has_user_info(value):
            left_out[name] = "its address carries a user name"
            stops.append(LaunchStop((name,), "the proxy address carries a user name"))
        elif name in _INDEX_NAMES and _has_user_info(value):
            left_out[name] = "its address carries a user name"
        else:
            env[name] = value
    return Inherited(env, left_out, tuple(stops))
