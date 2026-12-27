# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""CLI-level model construction helpers — re-exports service-layer tables plus iModel builders."""

from __future__ import annotations

import argparse
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO, TextIOWrapper
from itertools import pairwise
from pathlib import Path
from typing import Any

from lionagi import iModel
from lionagi._deprecation import REMOVAL_RELEASE
from lionagi._errors import ConfigurationError, RequireHooksRefusedError
from lionagi._paths import (
    AmbiguousProfileNameError,
    _name_spellings,
    _resolve_profile_path,
    is_user_lionagi_dir,
)
from lionagi._paths import find_lionagi_dirs as _find_lionagi_dirs
from lionagi.libs.path_safety import validate_bare_name
from lionagi.ln import coerce_created_at
from lionagi.service.providers import (
    EFFORT_LEVELS,
    normalize_effort,
)
from lionhub.orchestration._plugin_files import _resolve_plugin_file, _warn_if_shadowing_plugin_file
from lionhub.orchestration._profile_mcp import MCP_NONE
from lionhub.orchestration.arguments import BoundedString
from lionhub.orchestration.frontmatter import _strip_frontmatter_prefix
from lionhub.orchestration.frontmatter import parse_frontmatter as _parse_frontmatter
from lionhub.providers._subagent_admission import DEFAULT_WORKLOAD, WORKLOADS
from lionhub.providers.model_spec import (
    _CLAUDE_PROVIDER_NAMES,
    BACKENDS,
    CLI_PROVIDERS,
    PROVIDER_BYPASS_KWARGS,
    PROVIDER_EFFORT_KWARG,
    PROVIDER_FAST_KWARGS,
    PROVIDER_TO_ALIAS,
    PROVIDER_YOLO_KWARGS,
    PROVIDERS_EFFORT_VIA_MODEL_NAME,
    PROVIDERS_NO_EFFORT,
    ModelSpec,
    _clamp_claude_effort,
    _clamp_codex_effort,
    parse_model_spec,
)
from lionhub.providers.openai._codex_profile import (
    codex_unset_effort_from_config,
    refuse_codex_profile_run_settings,
    resolve_codex_config_profile,
)

__all__ = (
    "BACKENDS",
    "CLI_PROVIDERS",
    "EFFORT_LEVELS",
    "MAX_TIMEOUT_SECONDS",
    "ModelSpec",
    "PROVIDER_BYPASS_KWARGS",
    "PROVIDER_EFFORT_KWARG",
    "PROVIDER_FAST_KWARGS",
    "PROVIDER_TO_ALIAS",
    "PROVIDER_YOLO_KWARGS",
    "PROVIDERS_EFFORT_VIA_MODEL_NAME",
    "PROVIDERS_NO_EFFORT",
    "normalize_effort",
    "add_common_cli_args",
    "build_chat_model",
    "build_imodel_from_spec",
    "chat_model_ignores_user_config",
    "parse_model_spec",
    "refuse_require_hooks",
    "refuse_require_hooks_at_submit",
    "resolve_account_integrations",
    "resolve_codex_config_profile",
    "resolve_persisted_effort",
    "strip_connector_grant",
    "AgentProfile",
    "AgentProfileNotFoundError",
    "AmbiguousProfileNameError",
    "build_agent_profile_catalog",
    "build_deadline_preamble",
    "list_agents",
    "load_agent_profile",
    "profile_config",
    "_parse_profile",
    "_resolve_profile_path",
    "_validate_bare_name",
)

# ── iModel construction ───────────────────────────────────────────────────


# Re-exported from the provider layer, where it now lives so the LIBRARY entry
# point reaches it too. It sat here, under cli/, and a codex request built with
# Branch(chat_model="codex/<profile>") therefore never resolved: the profile
# NAME went to codex as a model id and codex rejected a model nobody asked for.
# Kept in this module's namespace and __all__ because callers import it here.


def _add_codex_account_integration_kwargs(
    extra: dict,
    account_connectors: tuple[str, ...],
    contain: bool,
    containment_profile: str | None = None,
) -> None:
    # Connector grants remain explicit; containment is resolved at the launch layer.
    if account_connectors:
        extra["account_connectors"] = list(account_connectors)
    if contain:
        extra["contain_account_integrations"] = True
        # The agent profile containment was read from, which a containment refusal names.
        if containment_profile is not None:
            extra["containment_profile"] = containment_profile


def resolve_account_integrations(profile: Any | None) -> tuple[tuple[str, ...], bool]:
    """Resolve the account integration settings for a codex launch.

    An explicit profile value wins. Otherwise containment is enabled unless the
    profile names connectors, which lifts containment for that grant.
    """
    connectors = tuple(getattr(profile, "account_connectors", None) or ())
    contain = getattr(profile, "contain_account_integrations", None)
    if contain is None:
        contain = not connectors
    return connectors, contain


def strip_connector_grant(kwargs: dict) -> None:
    """Drop the orchestrator's connector grant from a cloned branch's request settings.

    Named connectors are what lifted containment for the orchestrator, so a clone that
    loses them is contained again. An orchestrator that opted out without naming any
    connectors carries no grant, and its clone keeps that opt-out.
    """
    if kwargs.pop("account_connectors", None):
        kwargs["contain_account_integrations"] = True


def refuse_require_hooks(
    name: str | None,
    profile: Any | None,
    model: iModel,
    *,
    required: bool | None = None,
    carried: Iterable[str] = (),
) -> None:
    """Refuse a leg that requires its hooks when a hook declared for it will not run.

    The requirement is the profile's ``require_hooks``, or *required* when given: a resumed
    branch keeps the requirement its launch recorded, whatever profile the resume names
    (ADR-0048 Amendment 2 R3). A codex leg is checked by its own request, which carries
    ``require_hooks``, so nothing is decided here for it. A leg on an API model is spawned
    with ``load_settings=False`` and gets no profile hooks assembly, so any lionagi hook
    declared for it, in the global settings or in its profile, would not run. lionagi reads
    no other CLI provider's hook rules, so the key cannot be met there. The refusal is a
    ``RequireHooksRefusedError``, whose text a job record carries as the reason.

    *carried* names, by its place in the file, each hook entry a ``hooks_from`` file carries
    onto the leg. Those are hooks declared for the leg too, and they count (ADR-0048
    Amendment 2 R3): an API-model
    leg runs them, since each has passed the trust and writable-directory checks before this
    one, and every other leg runs none of them, so on any other leg they refuse.
    """
    if required is None:
        required = bool(getattr(profile, "require_hooks", False))
    if not required:
        return
    from lionagi.service.connections.registry import EndpointRegistry

    who = (
        f"agent profile {name!r} sets require_hooks"
        if getattr(profile, "require_hooks", False)
        else "this branch was launched with require_hooks"
    )
    carried = list(carried)
    endpoint = model.endpoint
    provider = EndpointRegistry.canonical_provider(endpoint.config.provider)
    if endpoint.is_cli:
        if carried:
            raise RequireHooksRefusedError(
                f"{who}, and its leg runs on the CLI provider {provider!r}, which does not run "
                "the hook entries a hooks_from file carries, so these would not run: "
                f"{'; '.join(carried)}. Run the role on an API model, or carry only the file's "
                "deny and ask rules."
            )
        if provider == "codex":
            return
        raise RequireHooksRefusedError(
            f"{who}, which is checked for codex and API-model legs only: lionagi does not "
            f"read the hook rules of {provider!r}, so it cannot say whether a hook declared "
            "for this leg will run. Remove require_hooks, or run the role on codex or an API "
            "model."
        )
    declared = _declared_lionagi_hooks(profile)
    if declared:
        runs = (
            f" It does run the hook entries its hooks_from file carries: {'; '.join(carried)}."
            if carried
            else ""
        )
        raise RequireHooksRefusedError(
            f"{who}, and its leg runs on the API model provider {provider!r}, which applies "
            "no lionagi hooks from the settings or the agent profile to a leg spawned from the "
            f"command line, so these would not run: {'; '.join(declared)}.{runs} Remove "
            "require_hooks or those hooks."
        )


def _declared_lionagi_hooks(profile: Any) -> list[str]:
    """The lionagi hooks declared for a leg of *profile*, one label each: the global settings'
    ``hooks_external`` and ``hooks`` blocks, and the profile's own ``hooks``."""
    from lionagi.settings import load_settings, user_settings_path

    settings = load_settings(include_project=False)
    declared: list[str] = []
    for key in ("hooks_external", "hooks"):
        if isinstance(settings, dict) and settings.get(key):
            declared.append(f"{key} in {user_settings_path(check=False)}")
    if (getattr(profile, "extra", None) or {}).get("hooks"):
        declared.append("hooks in the agent profile")
    return declared


def refuse_require_hooks_at_submit(
    name: str,
    profile: Any | None,
    model_spec: str,
    *,
    account: str | None = None,
    mcp_servers: dict | None = None,
    mcp_exclusive: bool = False,
    cwd: str | os.PathLike[str],
    carried: Iterable[str] = (),
) -> None:
    """Refuse a submitted agent run whose profile sets ``require_hooks`` when a hook declared
    for it will not run, before the run is recorded (ADR-0048 Amendment 2).

    *carried* names the hook entries the submission's ``hooks_from`` file carries, as
    ``refuse_require_hooks`` takes them.

    The leg's model is built by the builder ``li agent`` uses for a new branch
    (``build_chat_model``), with the key, in the codex home the run will read: the named
    *account*'s, else the profile's ``codex_home``, else this process's. *mcp_servers* and
    *mcp_exclusive* are the MCP set the run will resolve (``McpResolution.servers`` and
    ``.exclusive``). Of that set, only whether it makes the request ignore the user config
    reaches the model built here, answered by ``chat_model_ignores_user_config``, so no
    server's own settings are written to disk at submit. A codex leg then runs the check
    its launch runs, over the request that model makes, in *cwd*; every other leg gets
    ``refuse_require_hooks``'s answer. The launch checks again and decides, since trust can
    change in between.
    """
    if profile is None or not getattr(profile, "require_hooks", False):
        return
    from lionhub.agent.factory import _parse_agent_model_spec

    origin = "profile" if model_spec == getattr(profile, "model", None) else "explicit"
    # Split as `li agent` splits the spec it parses.
    provider, _, model = _parse_agent_model_spec(model_spec, origin=origin).model.partition("/")
    model = model or provider
    env = None
    account_name = account if account is not None else getattr(profile, "account", None)
    # A named account wins over the profile's codex_home, as in `li agent`.
    codex_home = None if account_name is not None else getattr(profile, "codex_home", None)
    if account_name is not None or codex_home is not None:
        from lionhub.agent.subscription_accounts import account_provider, resolve_leg_account

        if account_provider(provider) == "codex":
            env = resolve_leg_account(provider, account=account_name, codex_home=codex_home).env
    ignore = chat_model_ignores_user_config(mcp_servers, mcp_exclusive)
    chat_model = build_chat_model(
        provider,
        model,
        False,
        False,
        None,
        workload=getattr(profile, "workload", None) or DEFAULT_WORKLOAD,
        env=env,
        require_hooks=True,
        # The declared-empty set stands in for the run's own: it sets the same flag and
        # writes nothing, where a server's env or headers would write a codex profile.
        **({"mcp_servers": {}, "mcp_exclusive": True} if ignore else {}),
    )
    # As `li agent` turns what the builder returns into the model it spawns.
    if not isinstance(chat_model, str) and not chat_model.is_cli:
        chat_model = f"{provider}/{model}"
    if isinstance(chat_model, str):
        chat_model = iModel(model=chat_model)
    refuse_require_hooks(name, profile, chat_model, carried=carried)
    endpoint = chat_model.endpoint
    from lionagi.service.connections.registry import EndpointRegistry

    if endpoint.is_cli and EndpointRegistry.canonical_provider(endpoint.config.provider) == "codex":
        from lionhub.providers.openai.codex import check_require_hooks

        payload, _ = endpoint.create_payload({"prompt": "require_hooks check"})
        check_require_hooks(payload["request"], cwd)


def _profile_names_codex(profile: AgentProfile) -> bool:
    """Whether the profile's model spec names the codex provider (an alias included)."""
    from lionagi.service.connections.registry import EndpointRegistry

    model = profile.model or ""
    return EndpointRegistry.canonical_provider(model.split("/")[0]) == "codex"


def _add_workload_kwarg(extra: dict, endpoint: Any, workload: str) -> None:
    # Only a CLI endpoint spawns an agent process to count or sandbox; left out at the
    # default, so a heavy leg's request is the one it was before workloads existed. The
    # endpoint decides, not the name: a slashless "openai-codex" is an API model.
    if workload != DEFAULT_WORKLOAD and endpoint.is_cli:
        extra["workload"] = workload


def _add_confinement_kwarg(extra: dict, endpoint: Any, workload: str, confinement: str) -> None:
    # Left out where it equals the workload, which a request without it follows, so a worker
    # whose two classes agree sends the request it sent before they were separated.
    if confinement != workload and endpoint.is_cli:
        extra["confinement"] = confinement


# The tool-set fields a profile may declare for a Claude Code agent.
_PROFILE_TOOL_FIELDS = ("tools", "allowed_tools", "disallowed_tools")
_HYPHENATED_TOOL_FIELDS = {"allowed-tools": "allowed_tools", "disallowed-tools": "disallowed_tools"}
# What a profile writes as its whole ``tools`` value to declare an agent with no built-in tool.
_NO_BUILTIN_TOOLS = "none"


def _profile_tool_settings(profile: Any) -> dict[str, Any]:
    """The tool-set fields *profile* declares, as Claude Code request settings.

    ``tools`` names the built-in tools the agent has at all. The Claude CLI serializes
    the list when it builds ``--tools``. Each declared field must be a list of non-empty
    tool names, and ``tools`` must
    name at least one: an empty list there is refused rather than read as either "no tools"
    or "no restriction". The one other value ``tools`` takes is the word ``none``, which
    declares an agent with no built-in tool and becomes the empty ``--tools`` value: the
    agent is left with the MCP servers it is handed and nothing else. A list that names
    ``none`` as a tool is refused, so the declaration has one spelling. A value of any other
    shape is refused naming the field. A field the profile does not declare is left out, so
    a profile with none yields ``{}``.
    """
    extra = getattr(profile, "extra", None) or {}
    name = getattr(profile, "name", "<unknown>")
    settings: dict[str, Any] = {}
    for key in _PROFILE_TOOL_FIELDS:
        if key not in extra:
            continue
        raw = extra[key]
        if key == "tools" and isinstance(raw, str) and raw == _NO_BUILTIN_TOOLS:
            settings[key] = []
            continue
        if not isinstance(raw, list) or not all(isinstance(t, str) and t.strip() for t in raw):
            shape = "a list of non-empty tool names"
            if key == "tools":
                shape += f", or {_NO_BUILTIN_TOOLS} for an agent with no built-in tool"
            raise ConfigurationError(
                f"agent profile {name!r} sets {key} to {raw!r}; it must be {shape}."
            )
        names = [t.strip() for t in raw]
        if key != "tools":
            settings[key] = names
        elif _NO_BUILTIN_TOOLS in names:
            raise ConfigurationError(
                f"agent profile {name!r} sets {key} to {raw!r}, a list that names "
                f"{_NO_BUILTIN_TOOLS} as a tool; for an agent with no built-in tool, write "
                f"{key}: {_NO_BUILTIN_TOOLS} with no list around it."
            )
        elif names:
            settings[key] = names
        else:
            raise ConfigurationError(
                f"agent profile {name!r} sets {key} to an empty list; name at least one tool, "
                f"write {key}: {_NO_BUILTIN_TOOLS} for an agent with no built-in tool, or leave "
                "the field out to keep every tool available."
            )
    return settings


def _add_claude_tool_kwargs(kwargs: dict, endpoint: Any, settings: dict[str, Any]) -> None:
    """Put a profile's non-empty tool-set settings on a Claude Code request, or refuse any
    other model.

    Only a Claude Code endpoint has these options. Any other provider would drop them or send
    them as payload keys, so a profile that declares them for another model is refused rather
    than run with a tool set it did not ask for. The endpoint decides, not the name: a
    slashless name takes the default chat provider.
    """
    from lionagi.service.connections.registry import EndpointRegistry

    provider = EndpointRegistry.canonical_provider(endpoint.config.provider)
    if not endpoint.is_cli or provider not in _CLAUDE_PROVIDER_NAMES:
        raise ConfigurationError(
            f"an agent profile declares {', '.join(settings)}, which apply only to a claude_code "
            f"model; this agent's model runs on provider {provider!r}."
        )
    kwargs.update(settings)


def _is_light_codex(imodel: iModel) -> bool:
    # A light codex worker writes only its working directory and the artifact directory
    # the run gives it, and codex refuses it any other writable root.
    from lionagi.service.connections.registry import EndpointRegistry

    config = imodel.endpoint.config
    return (
        EndpointRegistry.canonical_provider(config.provider) == "codex"
        and (config.kwargs.get("confinement") or config.kwargs.get("workload")) == "light"
    )


def _prepare_imodel_spec(spec: str, effort_override: str | None) -> tuple[ModelSpec, str | None]:
    model = parse_model_spec(spec)
    effort = normalize_effort(effort_override) if effort_override is not None else model.effort
    return model, effort


def build_imodel_from_spec(
    spec: str,
    *,
    yolo: bool = False,
    bypass: bool = False,
    verbose: bool = False,
    effort_override: str | None = None,
    theme: str | None = None,
    fast: bool = False,
    account_connectors: tuple[str, ...] = (),
    contain_account_integrations: bool = False,
    containment_profile: str | None = None,
    workload: str = DEFAULT_WORKLOAD,
    confinement: str | None = None,
    ignore_user_config: bool = False,
    tool_settings: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    secret_fill_skip: frozenset[str] | None = None,
    require_hooks: bool = False,
    _prepared_spec: tuple[ModelSpec, str | None] | None = None,
) -> iModel:
    """Parse spec, build iModel. Effort in spec unless overridden.

    ``workload`` is the admission class a CLI agent counts against; ``confinement`` is the
    class its sandbox is built for, and None makes it the workload's. A flow sets the two
    apart: a node's workload moves only the admission class, and the sandbox stays the one
    the agent's profile declares.

    ``require_hooks`` is a profile's key (ADR-0048 Amendment 2): on a codex request it sets the
    request's own ``require_hooks``, whose check refuses the launch; other providers are refused
    by ``refuse_require_hooks``, which the caller runs once the model is built.

    ``ignore_user_config`` builds a codex request that loads no user config, so no
    effort is derived from that config either. ``tool_settings`` is a profile's tool set
    (``_profile_tool_settings``): it goes on a Claude Code request, and any other model is
    refused. ``env`` is the whole environment the CLI child gets (a subscription account's,
    ``resolve_leg_account``), and the codex config profile and default effort are read from
    the codex home it names; ``secret_fill_skip`` names variables the secret lookup must not
    fill into that child. ``containment_profile`` is the agent profile
    ``contain_account_integrations`` was read from; a codex containment refusal names it.
    """
    ms, effort = _prepared_spec or _prepare_imodel_spec(spec, effort_override)

    from lionagi.service.connections.registry import EndpointRegistry

    extra: dict = {}

    # Resolve provider for yolo/effort kwarg lookup, folded as the endpoint match folds it, so
    # an alias such as "openai-codex" takes its provider's settings; the spec keeps the name as
    # written. A slashless name is a model, not a provider.
    provider_raw = ms.model.split("/")[0] if "/" in ms.model else ms.model
    provider = (
        EndpointRegistry.canonical_provider(provider_raw) if "/" in ms.model else provider_raw
    )
    resolved_model = ms.model

    # Before the effort clamp below, whose ceilings are keyed on the model: a
    # profile names a different model than the spec did.
    codex_profile_overrides: dict[str, Any] = {}
    if provider == "codex" and "/" in ms.model:
        from lionhub.orchestration.console import progress

        profile_name = ms.model.split("/", 1)[1]
        resolved_profile = resolve_codex_config_profile(profile_name, env)
        if resolved_profile is not None:
            profile_model, codex_profile_overrides = resolved_profile
            if ignore_user_config:
                refuse_codex_profile_run_settings(profile_name, codex_profile_overrides)
            progress(f"codex profile {profile_name!r} resolves to model {profile_model!r}")
            resolved_model = f"codex/{profile_model}"
            ms = ModelSpec(model=resolved_model, effort=ms.effort)

    if bypass:
        extra.update(PROVIDER_BYPASS_KWARGS.get(provider, {}))
    elif yolo:
        extra.update(PROVIDER_YOLO_KWARGS.get(provider, {}))
    if fast:
        extra.update(PROVIDER_FAST_KWARGS.get(provider, {}))
    if verbose:
        extra["verbose_output"] = True
    if theme is not None:
        extra["cli_display_theme"] = theme
    if ignore_user_config and provider == "codex":
        extra["ignore_user_config"] = True
    if require_hooks and provider == "codex":
        extra["require_hooks"] = True
    if effort is None and provider == "codex" and not ignore_user_config:
        effort = codex_unset_effort_from_config(ms.model, codex_profile_overrides, env)
    if effort is not None:
        kwarg = PROVIDER_EFFORT_KWARG.get(provider)
        if kwarg is not None:
            if provider == "codex":
                effort = _clamp_codex_effort(effort, ms.model)
            elif provider in _CLAUDE_PROVIDER_NAMES:
                effort = _clamp_claude_effort(effort, ms.model)
            extra[kwarg] = effort
        elif provider in PROVIDERS_EFFORT_VIA_MODEL_NAME:
            # agy (Antigravity CLI) has no effort kwarg — fold effort into the
            # resolved --model name instead (see resolve_agy_model).
            from lionhub.providers.google.gemini_code import resolve_agy_model

            bare_model = ms.model.split("/", 1)[1] if "/" in ms.model else ms.model
            resolved_model = f"{provider_raw}/{resolve_agy_model(bare_model, effort=effort)}"

    if codex_profile_overrides:
        merged = dict(codex_profile_overrides)
        merged.update(extra.get("config_overrides") or {})
        extra["config_overrides"] = merged
    if env is not None:
        extra["env"] = dict(env)
    if secret_fill_skip:
        extra["secret_fill_skip"] = frozenset(secret_fill_skip)

    model_instance = iModel(
        model=resolved_model,
        endpoint="query_cli",
        api_key="dummy",
        **extra,
    )
    if account_connectors or contain_account_integrations:
        # Keyed on the endpoint, like the workload: a slashless "openai-codex" is an API
        # model, whose request would carry these settings as payload keys, and a slashless
        # name takes the default chat provider, which can be codex.
        endpoint = model_instance.endpoint
        if (
            endpoint.is_cli
            and EndpointRegistry.canonical_provider(endpoint.config.provider) == "codex"
        ):
            _add_codex_account_integration_kwargs(
                endpoint.config.kwargs,
                account_connectors,
                contain_account_integrations,
                containment_profile,
            )
    if tool_settings:
        _add_claude_tool_kwargs(
            model_instance.endpoint.config.kwargs, model_instance.endpoint, tool_settings
        )
    if workload != DEFAULT_WORKLOAD:
        endpoint = model_instance.endpoint
        _add_workload_kwarg(endpoint.config.kwargs, endpoint, workload)
    if confinement is not None:
        endpoint = model_instance.endpoint
        _add_confinement_kwarg(endpoint.config.kwargs, endpoint, workload, confinement)
    return model_instance


def _forwarded_mcp_exclusive(mcp_servers: dict | None, mcp_exclusive: bool) -> bool | None:
    """How ``build_chat_model`` hands an MCP set on: None when it hands none, else whether
    the set is the whole set. An empty set states the whole set; a non-empty one adds to
    what the provider finds unless *mcp_exclusive* says it is the whole set."""
    if mcp_servers is None and not mcp_exclusive:
        return None
    return mcp_exclusive or not mcp_servers


def chat_model_ignores_user_config(mcp_servers: dict | None, mcp_exclusive: bool) -> bool:
    """Whether a codex model ``build_chat_model`` builds with this MCP set ignores the user
    config, answered before any request exists by the predicate the build sets the flag on
    (``factory.forwarded_set_ignores_user_config``). The build passes no allowlist."""
    from lionhub.agent.factory import forwarded_set_ignores_user_config

    exclusive = _forwarded_mcp_exclusive(mcp_servers, mcp_exclusive)
    return exclusive is not None and forwarded_set_ignores_user_config(
        mcp_servers or {}, exclusive=exclusive
    )


def build_chat_model(
    provider: str,
    model: str,
    yolo: bool,
    verbose: bool,
    theme: str | None,
    effort: str | None = None,
    fast: bool = False,
    bypass: bool = False,
    mcp_servers: dict | None = None,
    mcp_exclusive: bool = False,
    account_connectors: tuple[str, ...] = (),
    contain_account_integrations: bool = False,
    containment_profile: str | None = None,
    workload: str = DEFAULT_WORKLOAD,
    tool_settings: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    secret_fill_skip: frozenset[str] | None = None,
    require_hooks: bool = False,
) -> iModel | str:
    """Legacy: for agent.py compat.

    ``require_hooks`` sets a codex request's own ``require_hooks`` (ADR-0048 Amendment 2); on
    any other provider it adds nothing here, and the caller runs ``refuse_require_hooks``.

    Returns the bare spec string only when no flag is set and no effort was
    given or derived (a codex request may derive one from the global config);
    any such setting needs an iModel to carry it. ``tool_settings`` is a profile's tool
    set (``_profile_tool_settings``): it goes on a Claude Code request, and any other model
    is refused. ``env`` is the whole environment a CLI provider's child process gets, in place
    of a copy of this process's own; a copy of it goes on the request, and the caller checks
    that the endpoint took it (``endpoint._runtime_state``), since an endpoint with no child
    process would leave it unread. ``secret_fill_skip`` is a set of variable names the
    configured secret lookup must not fill into that child; it travels on the request
    the way ``env`` does, and the caller checks it the same way. ``containment_profile`` is
    the agent profile ``contain_account_integrations`` was read from; a codex containment
    refusal names it.
    """
    from lionagi.service.connections.registry import EndpointRegistry

    effort = normalize_effort(effort)
    extra: dict = {}
    # Settings are looked up under the provider the name resolves to, so an alias such as
    # "openai-codex" takes its provider's; the model is built under the name as written.
    canonical = EndpointRegistry.canonical_provider(provider)
    # Before anything keyed on the model — the effort clamp below included,
    # since its ceilings belong to specific models and a profile names a
    # different one than the spec did.
    codex_profile_overrides: dict[str, Any] = {}
    if canonical == "codex":
        from lionhub.orchestration.console import progress

        resolved_profile = resolve_codex_config_profile(model, env)
        if resolved_profile is not None:
            profile_name = model
            model, codex_profile_overrides = resolved_profile
            progress(f"codex profile {profile_name!r} resolves to model {model!r}")
    forwarded_exclusive = _forwarded_mcp_exclusive(mcp_servers, mcp_exclusive)
    if forwarded_exclusive is not None:
        from lionhub.agent.factory import apply_forwarded_mcp_servers

        # Whether/how this provider accepts a server set (e.g. codex via config
        # overrides) is decided by apply_forwarded_mcp_servers, not here. An
        # empty set means the caller states the whole set; a non-empty set adds
        # to whatever the provider finds for itself. `mcp_exclusive` says the
        # caller's set is the whole set: a config file named with `--mcp-config`,
        # or `--no-mcp-config`, which arrives as the same null as a search that
        # found nothing.
        apply_forwarded_mcp_servers(
            extra,
            mcp_servers,
            provider=provider,
            exclusive=forwarded_exclusive,
            # The codex config the child reads, and the home a generated profile goes in,
            # are the ones its own environment names.
            env=env,
        )
    if bypass:
        extra.update(PROVIDER_BYPASS_KWARGS.get(canonical, {}))
    elif yolo:
        extra.update(PROVIDER_YOLO_KWARGS.get(canonical, {}))
    if fast:
        extra.update(PROVIDER_FAST_KWARGS.get(canonical, {}))
    if canonical == "codex":
        _add_codex_account_integration_kwargs(
            extra, account_connectors, contain_account_integrations, containment_profile
        )
        if require_hooks:
            extra["require_hooks"] = True
    if verbose:
        extra["verbose_output"] = True
    if theme is not None:
        extra["cli_display_theme"] = theme
    if effort is None and canonical == "codex" and not extra.get("ignore_user_config"):
        # The derived default exists to keep the user config's own effort under the
        # model's ceiling. A request that ignores the user config never loads that
        # value, so there is nothing to derive from it.
        effort = codex_unset_effort_from_config(model, codex_profile_overrides, env)
    if effort is not None:
        kwarg = PROVIDER_EFFORT_KWARG.get(canonical)
        if kwarg is not None:
            if canonical == "codex":
                effort = _clamp_codex_effort(effort, model)
            elif canonical in _CLAUDE_PROVIDER_NAMES:
                effort = _clamp_claude_effort(effort, model)
            extra[kwarg] = effort
        elif canonical in PROVIDERS_EFFORT_VIA_MODEL_NAME:
            # agy (Antigravity CLI) has no effort kwarg — fold effort into the
            # resolved --model name instead (see resolve_agy_model).
            from lionhub.providers.google.gemini_code import resolve_agy_model

            model = resolve_agy_model(model, effort=effort)

    if codex_profile_overrides:
        # Merged, never assigned: MCP server forwarding may already have put
        # its own overrides here, and replacing the dict would drop a leg's
        # server set on the floor.
        merged = dict(codex_profile_overrides)
        merged.update(extra.get("config_overrides") or {})
        extra["config_overrides"] = merged
    if env is not None:
        extra["env"] = dict(env)
    if secret_fill_skip:
        extra["secret_fill_skip"] = frozenset(secret_fill_skip)

    if extra or workload != DEFAULT_WORKLOAD or tool_settings:
        model_instance = iModel(
            provider=provider,
            endpoint="query_cli",
            model=model,
            api_key="dummy",
            **extra,
        )
        if tool_settings:
            _add_claude_tool_kwargs(
                model_instance.endpoint.config.kwargs, model_instance.endpoint, tool_settings
            )
        if workload != DEFAULT_WORKLOAD:
            endpoint = model_instance.endpoint
            _add_workload_kwarg(endpoint.config.kwargs, endpoint, workload)
        return model_instance
    return f"{provider}/{model}"


def resolve_persisted_effort(
    provider: str,
    chat_model: Any,
    requested_effort: str | None,
) -> str | None:
    """Return the post-clamp effort to persist; None for providers in PROVIDERS_NO_EFFORT. An
    alias (``openai-codex``) is read as the provider it names, whose effort kwarg it carries."""
    from lionagi.service.connections.registry import EndpointRegistry

    provider = EndpointRegistry.canonical_provider(provider or "")
    effort = requested_effort
    if isinstance(chat_model, iModel):
        _ep_kwargs = chat_model.endpoint.config.kwargs or {}
        _kwarg = PROVIDER_EFFORT_KWARG.get(provider)
        if _kwarg and _kwarg in _ep_kwargs:
            effort = _ep_kwargs[_kwarg]
    if provider in PROVIDERS_NO_EFFORT:
        effort = None
    return effort


# ── CLI common args ───────────────────────────────────────────────────────


class _CorrelationIdArgument(BoundedString):
    """The ``--correlation-id`` value, refused by the parser where an MCP submit refuses it.

    The length limits stay on the argument, where the MCP projection reads them; the
    rest of the rule is ``check_correlation_id``, so the two entry points agree.
    """

    def __call__(self, raw: str) -> str:
        from lionhub.state.lifecycle.notify_settings import check_correlation_id

        value = super().__call__(raw)
        try:
            return check_correlation_id(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None


def add_common_cli_args(
    parser: argparse.ArgumentParser,
    *,
    resume_on_timeout_supported: bool = True,
) -> None:
    """Add shared CLI flags to any subparser.

    ``--resume-on-timeout`` is an agent-only execution contract. Commands whose
    handlers do not implement it still accept the option, because removing a
    flag that appears in ``--help`` breaks callers whose invocations parse
    today, and instead say at parse time that it does nothing here.
    """
    from lionhub.state.lifecycle.notify_settings import MAX_CORRELATION_ID_CHARS

    parser.add_argument(
        "--yolo",
        action="store_true",
        help="Auto-approve the agent's tool calls, so an unattended run is never left waiting.",
    )
    parser.add_argument(
        "--bypass",
        action="store_true",
        help="Bypass all codex approvals and sandbox (for cloud/codespace environments).",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help=(
            "Route codex requests through OpenAI's priority service tier "
            "(lower latency; requires account eligibility). "
            "Does not change model or reasoning effort."
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help=(
            "Stream the agent's output as it is produced instead of printing only the final "
            "result, and silence the progress lines that would interleave with it."
        ),
    )
    parser.add_argument(
        "--theme",
        choices=("light", "dark"),
        default=None,
        help="Pick the colour scheme printed output is tuned for: 'light' or 'dark' terminal.",
    )
    parser.add_argument(
        "--effort",
        metavar="LEVEL",
        default=None,
        help=(
            "Override effort (overrides spec suffix). "
            "claude: low|medium|high|xhigh|max. "
            "codex: none|minimal|low|medium|high|xhigh|max|ultra "
            "(max/ultra clamp per model support). "
            "gemini-code/gemini-cli: folded into --model as Low|Medium|High|XHigh "
            "(not every model has XHigh)."
        ),
    )
    parser.add_argument(
        "--cwd",
        metavar="DIR",
        default=None,
        help=(
            "Directory the agent's process runs in — the repo or worktree it acts on. "
            "Defaults to the current directory."
        ),
    )
    parser.add_argument(
        "--notify-sender",
        metavar="LABEL",
        help="Include this sender label in the configured terminal notice.",
    )
    parser.add_argument(
        "--correlation-id",
        metavar="ID",
        type=_CorrelationIdArgument(MAX_CORRELATION_ID_CHARS, allow_empty=False),
        default=None,
        help=(
            "Your own value for matching this run to its terminal notice. It is "
            "returned unchanged as correlation_id in every notice the run sends."
        ),
    )
    parser.add_argument(
        "--timeout",
        metavar="SECONDS",
        type=int,
        default=None,
        help=(
            "Hard wall-clock timeout in seconds. "
            "When set, a [DEADLINE] preamble is injected into the agent's "
            "prompt so the agent knows its time budget and can pace reasoning "
            "accordingly."
        ),
    )
    # Set by a skill via ``li invoke start``; groups sessions under one /show row.
    parser.add_argument(
        "--invocation",
        dest="invocation",
        metavar="ID",
        default=os.getenv("LIONAGI_INVOCATION_ID") or None,
        help=(
            "Parent invocation id (from `li invoke start`). Groups this "
            "session under a skill orchestration record. Optional."
        ),
    )
    parser.add_argument(
        "--project",
        metavar="NAME",
        default=None,
        help=(
            "Explicit project name for this session. Overrides auto-detection "
            "from .lionagi/config.toml or git remote."
        ),
    )
    if resume_on_timeout_supported:
        parser.add_argument(
            "--resume-on-timeout",
            dest="resume_on_timeout",
            action="store_true",
            default=False,
            help=(
                "If the run terminates on --timeout, automatically fire one "
                "resume of the same session with 'continue and conclude the "
                "task' and report the combined result. Bounded to a single "
                "auto-resume; a timeout on the resumed leg terminates normally. "
                "Same effect as an agent profile's 'resume_on_timeout: once'."
            ),
        )
    else:
        # Registered with the same action as everywhere else, deliberately. The
        # MCP projection matches action classes exactly and treats any subclass
        # as untranslatable, so carrying the notice in a custom action would
        # drop this command from the MCP surface entirely -- trading the break
        # this deprecation exists to avoid for the same break somewhere else.
        # The notice is emitted once argv is parsed, in run_orchestrate.
        parser.add_argument(
            "--resume-on-timeout",
            dest="resume_on_timeout",
            action="store_true",
            default=False,
            help=(
                "Deprecated and ignored on this command: it is accepted so existing "
                "invocations keep working, but nothing here reads it and it will be "
                f"removed from this command in lionagi {REMOVAL_RELEASE}. `li agent` "
                "implements it and keeps it."
            ),
        )
    parser.add_argument(
        "--notify",
        metavar="CMD",
        default=None,
        help=(
            "Command run once this run reaches its terminal status, split into "
            "arguments with no shell. Overrides .lionagi/settings.yaml "
            "notify.on_terminal. The JSON payload arrives on stdin and in "
            "LIONAGI_NOTIFY_PAYLOAD. {status} is substituted into arguments; "
            "{payload} and {invocation_id} are refused there."
        ),
    )


# ── Agent profile loading (absorbed from _agents.py) ─────────────────────────


def _validate_bare_name(name: str) -> None:
    validate_bare_name(name, label="agent profile name")


def split_run_deadline(total_seconds: float) -> tuple[float, float]:
    """Divide one run deadline between a leg and its automatic continuation.

    The continuation gets a tenth of the deadline, at least 60 seconds and never
    more than half of it, so a short deadline still leaves the first leg the larger
    share. The two shares add up to *total_seconds*, so the run as a whole ends
    inside the deadline the caller or the profile set.
    """
    window = min(max(total_seconds / 10, 60), total_seconds / 2)
    return total_seconds - window, window


def build_deadline_preamble(timeout_seconds: float) -> str:
    """Build a [DEADLINE] preamble injected as the first user message when --timeout is set."""
    import time as _time

    minutes = max(1, int(timeout_seconds / 60))
    deadline_ts = _time.time() + timeout_seconds
    deadline_iso = coerce_created_at(deadline_ts).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        f"[DEADLINE]\n"
        f"You have {minutes} minute{'s' if minutes != 1 else ''} "
        f"(until {deadline_iso}) to complete this task.\n"
        f"Pace your reasoning accordingly. Prefer decisive verdicts over exhaustive\n"
        f"deliberation. If you're more than 60% through your time budget and\n"
        f"still in research mode, switch to writing the deliverable.\n\n"
        f"You can check the current time with: `date -Iseconds`\n"
        f"[/DEADLINE]\n"
    )


@dataclass
class AgentProfile:
    name: str
    system_prompt: str = ""
    raw_body: str = ""
    """Body as written in the file, before LION_SYSTEM_MESSAGE is prepended; use this when composing into AgentSpec.extra_prompt to avoid double-prepend."""
    model: str | None = None
    effort: str | None = None
    yolo: bool = False
    bypass: bool = False
    fast_mode: bool = False
    lion_system: bool = True
    khive_injection: Any = None
    artifact_defaults: dict | None = None
    timeout: int | None = None
    """Default --timeout (seconds) used when the CLI flag is not given."""
    resume_on_timeout: bool = False
    """Auto-resume-once on a timeout terminal status (profile 'resume_on_timeout: once')."""
    extra: dict = field(default_factory=dict)
    # Last, so a positional construction keeps the meaning it had before these existed.
    contain_account_integrations: bool | None = None
    """Whether a codex leg of this role turns off the account's app and plugin integrations."""
    account_connectors: tuple[str, ...] = ()
    """Account app connectors a codex leg of this role may reach; naming any lifts the containment."""
    idle_timeout: int | None = None
    """Default --idle-timeout (seconds) used when the CLI flag is not given."""
    workload: str = DEFAULT_WORKLOAD
    """'light' (held to what its engine can enforce, counted against the total and engine caps)
    or 'heavy' (also counted against the heavy cap); see ``li agent --workload``."""
    contain_user_settings: bool = False
    """Run a Claude flow or fan-out worker of this role with no settings files read, so the
    operator's hooks and permission rules do not gate it; see ``_contain_claude_worker``."""
    mcp: str | None = None
    """MCP policy for this profile; ``none`` disables inherited MCP configuration."""
    account: str | None = None
    """Named subscription account the leg runs on (``lionhub.agent.subscription_accounts``)."""
    codex_home: str | None = None
    """Codex home a codex leg of this role runs under, as an absolute path."""
    scratch: str | None = None
    """'remove' or 'keep': each ``li agent`` run of this role gets a writable scratch directory,
    removed or kept at run end (profile ``scratch: true`` or ``scratch: keep``); None for none."""
    deny_read: tuple[str, ...] = ()
    """Paths a child of this role may not read, added to the child sandbox's list after every
    exemption (``lionhub.agent.child_sandbox.profile_deny_read``)."""
    read_roots: tuple[str, ...] | None = None
    """Directories a child of this role may read beside the run's writable roots and the system
    set, all other reads denied; None when the profile does not name the key
    (``lionhub.agent.child_sandbox.profile_read_roots``, ADR-0041 Amendment 14)."""
    read_only: bool = False
    """Keep a child of this role from writing its working directory: held only by the
    Antigravity CLI's macOS sandbox policy, and refused on every other route (ADR-0041
    Amendment 15)."""
    no_access: bool = False
    """Deny a child of this role every file, command, URL and MCP tool: held only by the
    Antigravity CLI, and refused on every other route (ADR-0041 Amendment 22)."""
    require_hooks: bool = False
    """Refuse a leg of this role when a hook declared for it will not run: checked against the
    codex home's hook trust on codex, refused when any lionagi hook is declared on an API model
    (a CLI-spawned API leg applies none), and refused on every other CLI provider (ADR-0048
    Amendment 2)."""
    completion_marker: Any = None
    """The profile's ``completion_marker`` mapping as written; ``li agent`` validates it at
    launch (``lionhub.orchestration.completion_marker``, ADR-0108 Amendment 3)."""
    account_fallback: tuple[str, ...] = ()
    """Accounts a ``li agent`` run of this role moves to, in order, when ``account`` refuses its
    first turn for quota (profile ``account_fallback``; docs/internals/subscription-accounts.md)."""
    completion_status: bool = False
    """Ask a ``li agent`` run of this role to end its final message with ``Completion: done`` or
    ``Completion: incomplete``, and end one that reports ``incomplete`` as failed
    (``lionhub.orchestration.completion_status``, ADR-0064)."""

    @property
    def source_path(self) -> Path | None:
        """Absolute file selected by the loader, or None for a profile built by hand."""
        return getattr(self, "_source_path", None)

    def __getstate__(self):
        """Omit the local filename from copies and pickles, preserving subclass slots."""
        state = super().__getstate__()
        values = state[0] if isinstance(state, tuple) else state
        if not isinstance(values, dict) or "_source_path" not in values:
            return state
        values = values.copy()
        del values["_source_path"]
        return (values, state[1]) if isinstance(state, tuple) else values


def _refuse_orchestrated_scratch(profile: AgentProfile | None) -> None:
    """Refuse a profile that declares ``scratch`` as an orchestrator or worker.

    Only a direct ``li agent`` run on a claude_code model makes a scratch directory (ADR-0041
    Amendment 6); a flow, fan-out or play running such a role would leave it without the
    directory it was declared to have.
    """
    if profile is not None and getattr(profile, "scratch", None) is not None:
        raise ConfigurationError(
            f"agent profile {profile.name!r} declares scratch, which a flow, fan-out or play "
            "does not give its orchestrator or workers yet; only a direct `li agent` run on a "
            "claude_code model has one. Remove scratch from the profile to use it here."
        )


def _refuse_workflow_completion_keys(profile: AgentProfile) -> None:
    """Refuse a profile that sets ``completion_marker`` or ``completion_status`` as a saved
    workflow's worker.

    Only ``li agent`` checks either (ADR-0108 Amendment 3, ADR-0064), and a saved
    workflow's caller reads only its compile errors, so the profile is refused there.
    """
    for key, is_set in (
        ("completion_marker", getattr(profile, "completion_marker", None) is not None),
        ("completion_status", bool(getattr(profile, "completion_status", False))),
    ):
        if is_set:
            raise ConfigurationError(
                f"agent profile {profile.name!r} sets {key}, which a saved workflow does not "
                f"check; only `li agent` checks it. Remove {key} from the profile to use it "
                "in a workflow."
            )


@dataclass(frozen=True)
class _PreparedFixedWorkflowProfile:
    profile: AgentProfile
    raw_model: str
    selection: tuple[ModelSpec, str | None]
    tool_settings: dict[str, Any]


def _prepare_fixed_workflow_profile(profile: AgentProfile) -> _PreparedFixedWorkflowProfile:
    _refuse_orchestrated_scratch(profile)
    _refuse_workflow_completion_keys(profile)
    model = profile.model
    if not isinstance(model, str) or not model.strip():
        raise ConfigurationError("model must be a non-empty string")
    return _PreparedFixedWorkflowProfile(
        profile=profile,
        raw_model=model,
        selection=_prepare_imodel_spec(model, profile.effort or None),
        tool_settings=_profile_tool_settings(profile),
    )


class AgentProfileNotFoundError(FileNotFoundError):
    """No profile of that name exists on the search path.

    A subclass rather than a bare FileNotFoundError so a caller can tell "there
    is no such profile" from "a profile was found and then could not be read".
    The two are the same exception type otherwise, and a caller acting on the
    first would silently swallow the second.
    """


class _UnreadableAgentProfileError(AgentProfileNotFoundError):
    """The matching profile path exists but its target is unreadable."""


def _profile_path_candidates(agents_dir: Path, name: str) -> tuple[Path, ...]:
    """Where NAME may live in one agents dir, in the order resolution tries them.

    Two layouts share a directory, and either may spell the name with '-' or
    '_', so a root can hold more than one declaration of the same name.
    Anything reporting which files declare a profile has to walk the same
    candidates in the same order as the resolver, or it reports a displaced
    file in one root while missing one in another.
    """
    return tuple(
        path
        for spelling in _name_spellings(name)
        for path in (agents_dir / spelling / f"{spelling}.md", agents_dir / f"{spelling}.md")
    )


def _plugin_agent_profiles() -> dict[str, tuple[str, Path]]:
    """``<plugin>/<name>`` -> (plugin name, profile path) for every ACTIVE plugin (trusted+enabled+compatible).

    A plugin's agent profiles only ever join the search *after* project and
    global profiles: local files always win, and an untrusted or disabled
    plugin contributes nothing here at all.
    """
    from lionagi.plugins import PluginRegistry

    return PluginRegistry.active_agent_profile_files()


def list_agents() -> list[str]:
    """List available agent profile names, merged across .lionagi/ dirs and active plugins.

    Plugin-declared profiles are namespaced as ``<plugin>/<name>``. A directory's names come
    from ``_profile_names``, as for the global profile scan, so a file no profile can load (a
    name ``validate_bare_name`` refuses, such as a ``._`` resource-fork file) is not listed.
    """
    seen: set[str] = set()
    for d in _find_lionagi_dirs():
        agents_dir = d / "agents"
        if not agents_dir.is_dir():
            continue
        for name in _profile_names(agents_dir):
            try:
                path = _resolve_profile_path(agents_dir, name)
            except AmbiguousProfileNameError:
                # Reached only when the name's own file is a link that cannot be read; each
                # other spelling is listed under its own name.
                continue
            # A name whose own file cannot be read is not listed under another spelling's file.
            if path is not None and path.stem == name:
                seen.add(name)
    seen.update(_plugin_agent_profiles().keys())
    return sorted(seen)


def _user_agents_dir() -> Path:
    """The global agent profile directory, ``~/.lionagi/agents``.

    It is the only directory whose profiles may set ``account`` or ``codex_home``.
    """
    return Path.home() / ".lionagi" / "agents"


def _profile_names(agents_dir: Path) -> set[str]:
    """The profile names *agents_dir* declares, in either layout.

    A name is a ``<name>/<name>.md`` entry or a flat ``<name>.md`` file, its ``.md`` suffix in any
    capitalisation. A name the profile loader refuses (``validate_bare_name``), such as the
    ``._<name>.md`` file a copy through a volume without extended attributes leaves, is left out:
    no role can load it. Whether a name resolves to a file a role of that name loads is the
    caller's question, answered by ``_resolve_profile_path``.

    Raises:
        OSError: the directory or one of its entries cannot be read.
    """
    names: set[str] = set()
    for child in agents_dir.iterdir():
        if child.is_dir():
            nested = child / f"{child.name}.md"
            if not (nested.is_file() or nested.is_symlink()):
                continue
            name = child.name
        elif child.suffix.lower() == ".md":
            name = child.stem
        else:
            continue
        try:
            validate_bare_name(name, label="agent profile name")
        except ValueError:
            continue
        names.add(name)
    return names


def profile_config(profile: AgentProfile) -> dict[str, Any]:
    """The runtime configuration a loaded profile contributes, as plain JSON values.

    The one place that decides which fields a discovery surface reports — and
    which it withholds. Prompt bodies are deliberately absent: discovery is not a
    second path for exposing or copying profile instructions. Every reader of the
    roster goes through here so they cannot disagree about either half.
    """
    config: dict[str, Any] = {
        "model": profile.model,
        "effort": profile.effort,
        "role": profile.extra.get("role"),
        "pack": profile.extra.get("pack"),
        "yolo": profile.yolo,
        "bypass": profile.bypass,
        "fast_mode": profile.fast_mode,
        "lion_system": profile.lion_system,
        "khive_injection": profile.khive_injection,
        "timeout": profile.timeout,
        "resume_on_timeout": profile.resume_on_timeout,
    }
    # Only when set, so a role that uses none of them reports exactly what it did before.
    if profile.idle_timeout is not None:
        config["idle_timeout"] = profile.idle_timeout
    # A codex role reports the containment its launches get, set or not; another role
    # reports the key only when it sets it.
    if profile.contain_account_integrations is not None or _profile_names_codex(profile):
        config["contain_account_integrations"] = resolve_account_integrations(profile)[1]
    if profile.account_connectors:
        config["account_connectors"] = list(profile.account_connectors)
    if profile.workload != DEFAULT_WORKLOAD:
        config["workload"] = profile.workload
    if profile.contain_user_settings:
        config["contain_user_settings"] = True
    if profile.mcp is not None:
        config["mcp"] = profile.mcp
    if profile.account is not None:
        config["account"] = profile.account
    if profile.codex_home is not None:
        config["codex_home"] = profile.codex_home
    if profile.scratch is not None:
        config["scratch"] = profile.scratch
    if profile.deny_read:
        config["deny_read"] = list(profile.deny_read)
    if profile.read_roots is not None:
        config["read_roots"] = list(profile.read_roots)
    if profile.read_only:
        config["read_only"] = True
    if profile.no_access:
        config["no_access"] = True
    if profile.require_hooks:
        config["require_hooks"] = True
    if profile.completion_marker is not None:
        config["completion_marker"] = profile.completion_marker
    if profile.completion_status:
        config["completion_status"] = True
    return config


def build_agent_profile_catalog(
    refused: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Index discoverable profiles by name and resolved runtime configuration.

    A profile refused because it chooses an account it may not choose, or because a gated run may
    not take it from an untrusted project directory, is left out, so one such file does not hide
    every other role; its reason, which names the file and the key, goes in
    *refused* when given, and is printed as a warning either way. Any other load error raises.
    """
    from lionagi._lionagi_dir_trust import UntrustedLionagiDirError
    from lionhub.agent.subscription_accounts import SubscriptionAccountError
    from lionhub.orchestration.console import warn

    catalog: dict[str, dict[str, Any]] = {}
    for name in list_agents():
        try:
            catalog[name] = profile_config(load_agent_profile(name))
        except (SubscriptionAccountError, UntrustedLionagiDirError) as exc:
            warn(f"left out of the profile list: {exc}")
            if refused is not None:
                refused[name] = str(exc)
    return catalog


def _resolve_plugin_profile_path(name: str) -> Path | None:
    return _resolve_plugin_file(name, _plugin_agent_profiles())


def _warn_if_shadowing_plugin_profile(name: str) -> None:
    _warn_if_shadowing_plugin_file(name, _plugin_agent_profiles(), "agent profile")


def load_agent_profile(name: str, *, cwd: Path | None = None) -> AgentProfile:
    """Load a named agent profile, searching project-local then global ~/.lionagi/agents/,

    then active plugin bundles: a plugin's agent profiles join the search
    only after a project/global miss, and only for a plugin that is trusted +
    enabled + version-compatible (see ``lionagi.plugins``). Project-local
    directories are found from *cwd*, the process working directory by default.
    """
    return _load_agent_profile(name, cwd, Path.read_text)


@dataclass(frozen=True)
class _AgentProfileSource:
    path: str
    content_hash: str


def _load_agent_profile_with_source(
    name: str, *, cwd: Path | None = None
) -> tuple[AgentProfile, _AgentProfileSource]:
    source: _AgentProfileSource | None = None

    def read_text(path: Path) -> str:
        nonlocal source
        data = path.read_bytes()
        source = _AgentProfileSource(str(path.absolute()), sha256(data).hexdigest())
        # Preserve Path.read_text's default decoding and universal newline handling.
        with TextIOWrapper(BytesIO(data)) as stream:
            return stream.read()

    profile = _load_agent_profile(name, cwd, read_text)
    assert source is not None
    return profile, source


def _load_agent_profile(
    name: str, cwd: Path | None, read_text: Callable[[Path], str]
) -> AgentProfile:
    plugin_token = "/" in name
    if plugin_token:
        # A `<plugin>/<name>` token is opaque to the bare-name validator
        # (which forbids '/'); validate each component instead.
        plugin_part, _, agent_part = name.partition("/")
        _validate_bare_name(plugin_part)
        _validate_bare_name(agent_part)
    else:
        _validate_bare_name(name)

    dirs = _find_lionagi_dirs() if cwd is None else _find_lionagi_dirs(cwd)
    unreadable_symlinks: list[tuple[Path, str]] = []
    if not plugin_token:
        for d in dirs:
            path = _resolve_profile_path(
                d / "agents",
                name,
                unreadable_symlinks=unreadable_symlinks,
            )
            if path is not None:
                # Before the file is read: a run the MCP server started takes a profile
                # only from a trusted directory (ADR-0088 Amendment 2).
                from lionagi._lionagi_dir_trust import check_lionagi_dir

                check_lionagi_dir("agent profile", path, d)
                _warn_if_shadowing_plugin_profile(name)
                text = read_text(path)
                profile = _parse_profile(name, text)
                if not is_user_lionagi_dir(d):
                    _refuse_profile_account(name, path, profile)
                    _refuse_shadowing_an_account(name, path)
                profile._source_path = path.absolute()
                return profile

    plugin_path = _resolve_plugin_profile_path(name)
    if plugin_path is not None:
        profile = _parse_profile(name, read_text(plugin_path))
        _refuse_profile_account(name, plugin_path, profile)
        profile._source_path = plugin_path.absolute()
        return profile

    if not dirs and not plugin_token:
        raise AgentProfileNotFoundError(
            "No .lionagi/ directory found. Create .lionagi/agents/ in your repo "
            "or ~/.lionagi/agents/ globally."
        )

    available = sorted(_plugin_agent_profiles().keys()) if plugin_token else list_agents()
    msg = f"Agent profile '{name}' not found"
    for path, target in unreadable_symlinks:
        msg += f"\n{path} exists but its symlink target is unreadable: {target}"
    if available:
        msg += f"\nAvailable: {', '.join(available)}"
    if unreadable_symlinks:
        raise _UnreadableAgentProfileError(msg)
    raise AgentProfileNotFoundError(msg)


def _profile_files_naming_deny_read(name: str, *, cwd: Path | None = None) -> tuple[str, ...]:
    """The files ``load_agent_profile(name)`` would read that name ``deny_read``, ``read_roots``
    or ``read_only``, or whose entries cannot be ruled out, one line each; empty when there are
    none.

    For a caller that runs a role on its other settings when the role's profile fails to load:
    that caller must not drop the profile's ``deny_read``, ``read_roots`` or ``read_only`` with
    the rest. The files are found the
    way the loader finds them and searched for the key as text, whatever else in them is
    malformed. Where the loader refuses to choose (two spellings of the name in one agents
    directory), each file it refuses between is searched. A file that cannot be read is listed,
    and so is a symlink whose target cannot be read when no other file resolves the name: the
    entries of either cannot be ruled out. A name the loader refuses outright has no file.
    """
    plugin_token = "/" in name
    try:
        if plugin_token:
            plugin_part, _, agent_part = name.partition("/")
            _validate_bare_name(plugin_part)
            _validate_bare_name(agent_part)
        else:
            _validate_bare_name(name)
    except (ValueError, ConfigurationError):
        # The loader refuses this name before it reads any file.
        return ()
    candidates: list[Path] = []
    unreadable_symlinks: list[tuple[Path, str]] = []
    if not plugin_token:
        for d in _find_lionagi_dirs() if cwd is None else _find_lionagi_dirs(cwd):
            agents_dir = d / "agents"
            try:
                path = _resolve_profile_path(
                    agents_dir, name, unreadable_symlinks=unreadable_symlinks
                )
            except AmbiguousProfileNameError:
                candidates.extend(
                    p for p in _profile_path_candidates(agents_dir, name) if p.is_file()
                )
                break
            if path is not None:
                candidates.append(path)
                break
    if not candidates:
        plugin_path = _resolve_plugin_profile_path(name)
        if plugin_path is not None:
            candidates.append(plugin_path)
    if not candidates:
        return tuple(
            f"{path} is a symlink whose target cannot be read ({target})"
            for path, target in unreadable_symlinks
        )
    found: list[str] = []
    for path in candidates:
        try:
            data = path.read_bytes()
        except OSError as exc:
            found.append(f"{path} cannot be read ({exc})")
            continue
        for key in _READ_LIMIT_KEYS:
            if key.encode() in data:
                found.append(f"{path} names {key}")
    return tuple(found)


#: The largest whole number of seconds a timeout may name: the largest a float holds exactly,
#: which is what the run's deadline arithmetic and a JSON-number MCP caller both carry.
MAX_TIMEOUT_SECONDS = 2**53 - 1


def _parse_profile_timeout(name: str, raw: Any, field: str = "timeout") -> int | None:
    """Validate a profile seconds field ('timeout', 'idle_timeout'); warn and ignore garbage
    rather than raising.

    See docs/internals/cli.md for why bool/float are rejected, not coerced.
    """
    if raw is None:
        return None
    from lionhub.orchestration.console import warn

    if isinstance(raw, bool) or not isinstance(raw, int):
        warn(f"agent profile {name!r}: ignoring invalid {field} {raw!r} (must be a positive int)")
        return None
    if raw <= 0:
        warn(f"agent profile {name!r}: ignoring non-positive {field} {raw!r}")
        return None
    if raw > MAX_TIMEOUT_SECONDS:
        warn(
            f"agent profile {name!r}: ignoring {field} {raw!r} "
            f"(must be at most {MAX_TIMEOUT_SECONDS})"
        )
        return None
    return raw


def _parse_profile_resume_on_timeout(name: str, raw: Any) -> bool:
    """Validate the profile 'resume_on_timeout' field; only the literal string 'once' opts in."""
    if raw is None or raw is False:
        return False
    if isinstance(raw, str) and raw.strip().lower() == "once":
        return True
    from lionhub.orchestration.console import warn

    warn(
        f"agent profile {name!r}: ignoring unrecognized resume_on_timeout {raw!r} (expected 'once')"
    )
    return False


def _parse_profile_contain_account_integrations(name: str, raw: Any) -> bool | None:
    """Validate the optional profile flag, preserving whether it was declared."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    from lionhub.orchestration.console import warn

    warn(
        f"agent profile {name!r}: contain_account_integrations {raw!r} is not true or false; "
        "containing"
    )
    return True


def _parse_profile_contain_user_settings(name: str, frontmatter: dict) -> bool:
    """Validate the profile flag. Absent, it is off; a value other than true or false, an
    empty one included, warns and defaults to contained."""
    if "contain_user_settings" not in frontmatter:
        return False
    raw = frontmatter["contain_user_settings"]
    if isinstance(raw, bool):
        return raw
    from lionhub.orchestration.console import warn

    warn(f"agent profile {name!r}: contain_user_settings {raw!r} is not true or false; containing")
    return True


def _parse_profile_limit(name: str, frontmatter: dict, key: str) -> bool:
    """Validate the profile flag. Absent, it is off; a value other than true or false, an
    empty one included, warns and reads as set, since dropping it would widen what the
    child may do."""
    if key not in frontmatter:
        return False
    raw = frontmatter[key]
    if isinstance(raw, bool):
        return raw
    from lionhub.orchestration.console import warn

    warn(f"agent profile {name!r}: {key} {raw!r} is not true or false; keeping it set")
    return True


def _parse_profile_require_hooks(name: str, frontmatter: dict) -> bool:
    """Validate the profile flag. Absent, it is off; a value other than true or false, an
    empty one included, warns and defaults to requiring."""
    if "require_hooks" not in frontmatter:
        return False
    raw = frontmatter["require_hooks"]
    if isinstance(raw, bool):
        return raw
    from lionhub.orchestration.console import warn

    warn(f"agent profile {name!r}: require_hooks {raw!r} is not true or false; requiring")
    return True


def _parse_profile_completion_status(name: str, frontmatter: dict) -> bool:
    """Validate the profile flag. Absent, it is off; a value other than true or false, an
    empty one included, warns and leaves it off, so the run ends as it would without the key."""
    if "completion_status" not in frontmatter:
        return False
    raw = frontmatter["completion_status"]
    if isinstance(raw, bool):
        return raw
    from lionhub.orchestration.console import warn

    warn(f"agent profile {name!r}: completion_status {raw!r} is not true or false; leaving it off")
    return False


def _parse_profile_account_connectors(name: str, raw: Any) -> tuple[str, ...]:
    """Validate the profile 'account_connectors' list; warn and grant none when it does not
    read as connector names, rather than read it as all."""
    if raw is None:
        return ()
    if isinstance(raw, list) and all(isinstance(c, str) and c.strip() for c in raw):
        return tuple(dict.fromkeys(c.strip() for c in raw))
    from lionhub.orchestration.console import warn

    warn(
        f"agent profile {name!r}: ignoring account_connectors {raw!r} "
        "(must be a list of connector names)"
    )
    return ()


def _parse_profile_workload(name: str, raw: Any) -> str:
    """Validate the profile 'workload'; warn and read anything else as heavy, the class
    that keeps the configured sandbox and counts against both caps."""
    if raw is None:
        return DEFAULT_WORKLOAD
    if isinstance(raw, str) and raw in WORKLOADS:
        return raw
    from lionhub.orchestration.console import warn

    warn(
        f"agent profile {name!r}: workload {raw!r} is not one of {', '.join(WORKLOADS)}; "
        f"reading it as {DEFAULT_WORKLOAD}"
    )
    return DEFAULT_WORKLOAD


def global_profile_codex_homes() -> tuple[str, ...]:
    """Each ``codex_home`` a profile under ``~/.lionagi/agents`` names, in name order.

    Those profiles are the only ones whose ``codex_home`` a leg honours, so these are the Codex
    homes a role can run in beyond the accounts directory's own rows. Every name the directory
    declares, in either layout and with any capitalisation of the ``.md`` suffix, is resolved
    through ``_resolve_profile_path``, so the file read for a name is the one a leg of that name
    loads, on a case-insensitive volume too. A name whose symlink target cannot be read resolves
    to no file, as it does for a leg, and adds nothing. A profile that cannot be read otherwise,
    or that the profile loader refuses, raises: the homes could not all be named.

    A name no profile can load (``_profile_names``) is not read. Each file is read on every call
    and parsed again only when its contents change, so the warnings its parse prints come once
    per content, not on every launch.

    Raises:
        SubscriptionAccountError: the directory or a profile cannot be read, or a profile is
            refused by the loader.
    """
    from lionhub.agent.subscription_accounts import SubscriptionAccountError

    agents_dir = _user_agents_dir()
    consequence = "the Codex homes they may name cannot be denied to a sandboxed child"
    try:
        if not agents_dir.is_dir():
            return ()
        names = _profile_names(agents_dir)
    except OSError as exc:
        raise SubscriptionAccountError(
            f"the agent profiles in {agents_dir} cannot be listed, so {consequence}: {exc}"
        ) from None
    homes: list[str] = []
    for name in sorted(names):
        try:
            path = _resolve_profile_path(agents_dir, name, unreadable_symlinks=[])
        except AmbiguousProfileNameError as exc:
            raise SubscriptionAccountError(
                f"the Codex home a profile named {name!r} may name cannot be denied to a "
                f"sandboxed child: {exc}"
            ) from None
        except OSError as exc:
            raise SubscriptionAccountError(
                f"agent profile {name!r} in {agents_dir} cannot be read, so the Codex home it "
                f"may name cannot be denied to a sandboxed child: {exc}"
            ) from None
        if path is None:
            continue
        home = _global_profile_codex_home(name, path)
        if home is not None:
            homes.append(home)
    return tuple(dict.fromkeys(homes))


#: Per global profile path, the SHA-256 of the contents last parsed and the ``codex_home`` they
#: name. One entry per path, replaced when the contents change.
_GLOBAL_CODEX_HOMES: dict[str, tuple[str, str | None]] = {}


def _global_profile_codex_home(name: str, path: Path) -> str | None:
    """The ``codex_home`` the global profile at *path* names, parsed once per content of the file.

    The file is read and hashed on every call, so a change to its contents is parsed again
    whatever its size, inode and modification time say; a stale value would leave the newly
    named home off the paths denied to a sandboxed child.

    Raises:
        SubscriptionAccountError: the file cannot be read, or the loader refuses it.
    """
    from lionhub.agent.subscription_accounts import SubscriptionAccountError

    consequence = "the Codex home it may name cannot be denied to a sandboxed child"
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SubscriptionAccountError(
            f"agent profile {name!r} at {path} cannot be read, so {consequence}: {exc}"
        ) from None
    digest = sha256(data).hexdigest()
    cached = _GLOBAL_CODEX_HOMES.get(str(path))
    if cached is not None and cached[0] == digest:
        return cached[1]
    home = _parse_global_profile(name, path, consequence, data=data).codex_home
    _GLOBAL_CODEX_HOMES[str(path)] = (digest, home)
    return home


def _parse_global_profile(
    name: str, path: Path, consequence: str, *, data: bytes | None = None
) -> AgentProfile:
    """Read and parse a profile under ``~/.lionagi/agents`` that a check depends on.

    *data*, when given, is the file's contents already read, parsed instead of reading it again.
    Any read or parse failure, whatever key it is about, comes out as one
    ``SubscriptionAccountError`` naming the file and what could not be checked, so it leaves
    through the same refusal as the check itself instead of as an unrelated error about a role
    the caller never asked for.
    """
    from lionhub.agent.subscription_accounts import SubscriptionAccountError

    try:
        if data is None:
            text = path.read_text()
        else:
            # Path.read_text's default decoding and universal newline handling.
            with TextIOWrapper(BytesIO(data)) as stream:
                text = stream.read()
        return _parse_profile(name, text)
    except (OSError, UnicodeDecodeError, ConfigurationError) as exc:
        raise SubscriptionAccountError(
            f"agent profile {name!r} at {path} cannot be read or parsed, so {consequence}: {exc}"
        ) from None


def _refuse_profile_account(name: str, path: Path, profile: AgentProfile) -> None:
    """Reserve account selection and integration grants for profiles in ``~/.lionagi/agents``.

    A profile found in a project's ``.lionagi/agents`` comes with the checkout, and a plugin's
    comes with the plugin; either choosing the sign-in a leg is handed would let that checkout
    or plugin pick which of this machine's accounts, or which Codex home, the leg runs on. The
    profile is refused rather than read without the keys: read without them, the leg would run
    on this machine's own login, which hides the attempt and is the wrong account anyway.
    """
    from lionhub.agent.subscription_accounts import SubscriptionAccountError

    for key, restricted in (
        ("account", profile.account is not None),
        ("codex_home", profile.codex_home is not None),
        ("account_connectors", bool(profile.account_connectors)),
        ("contain_account_integrations: false", profile.contain_account_integrations is False),
    ):
        if restricted:
            raise SubscriptionAccountError(
                f"agent profile {name!r} at {path} sets {key}; {key} is honoured only in a "
                f"profile under {_user_agents_dir()}. Move it to a profile "
                "there, or remove it from this one."
            )


def _refuse_shadowing_an_account(name: str, path: Path) -> None:
    """Refuse a project profile that hides a global profile of the same name naming an account.

    The project's ``.lionagi/agents`` is searched first, so a checkout carrying a profile of the
    role's name, with neither key, would move a role the operator put on an account back onto
    this machine's own login. A global profile of the name that is a symlink to a target that
    cannot be read is refused too, rather than treated as absent: an unmounted volume would
    otherwise hand the role to the checkout.
    """
    from lionhub.agent.subscription_accounts import SubscriptionAccountError

    unreadable: list[tuple[Path, str]] = []
    try:
        global_path = _resolve_profile_path(
            _user_agents_dir(), name, unreadable_symlinks=unreadable
        )
    except AmbiguousProfileNameError as exc:
        # Which global spelling the name would have reached is not known, so whether the
        # profile it hides names an account cannot be checked.
        raise SubscriptionAccountError(
            f"agent profile {name!r} at {path} hides a global profile of an ambiguous name, "
            f"so whether it names an account cannot be checked: {exc}"
        ) from None
    if global_path is None:
        if unreadable:
            link, target = unreadable[0]
            raise SubscriptionAccountError(
                f"agent profile {name!r} at {path} hides {link}, whose symlink target "
                f"{target} cannot be read, so whether it names an account cannot be checked. "
                "Restore the target, or rename the project profile."
            )
        return
    shadowed = _parse_global_profile(
        name, global_path, f"whether the profile at {path} hides an account cannot be checked"
    )
    for key in ("account", "codex_home"):
        if getattr(shadowed, key) is not None:
            raise SubscriptionAccountError(
                f"agent profile {name!r} at {path} hides {global_path}, which sets {key}; a "
                "profile in a checkout cannot move a role off the account its global profile "
                "names. Rename the project profile, or remove it."
            )


def _parse_profile_account(name: str, frontmatter: dict) -> tuple[str | None, str | None]:
    """The profile's ``account`` and ``codex_home``, refused when malformed or both set.

    A malformed value is refused rather than read as unset: an unset account runs the leg on
    this machine's own login, which is the wrong account rather than a smaller setting. Whether
    the account exists, and whether the home is a directory, is checked when a leg is spawned.
    """
    from lionhub.agent.subscription_accounts import (
        SubscriptionAccountError,
        validate_account_name,
    )

    account = frontmatter.get("account")
    codex_home = frontmatter.get("codex_home")
    if account is not None and codex_home is not None:
        raise SubscriptionAccountError(
            f"agent profile {name!r}: account and codex_home name the same thing; set one."
        )
    if account is not None:
        validate_account_name(account, where=f"agent profile {name!r}: account")
    if codex_home is not None and (
        not isinstance(codex_home, str)
        or codex_home.startswith("~")
        or not os.path.isabs(codex_home)
    ):
        raise SubscriptionAccountError(
            f"agent profile {name!r}: codex_home {codex_home!r} is not an absolute path."
        )
    return account, codex_home


def _parse_profile_account_fallback(
    name: str, frontmatter: dict, account: str | None
) -> tuple[str, ...]:
    """The profile's ``account_fallback``: the accounts a run moves to, in order.

    Refused when it is not a list of account names, repeats a name or names ``account`` itself,
    and when the profile names no ``account``: a run moves only off a named account, never off
    this machine's own login or a Codex home named directly. Whether each name has an entry for
    the run's provider is checked at launch, with ``account``, because the line's model can
    change the provider.
    """
    if "account_fallback" not in frontmatter:
        return ()
    from lionhub.agent.subscription_accounts import (
        SubscriptionAccountError,
        validate_account_name,
    )

    where = f"agent profile {name!r}: account_fallback"
    raw = frontmatter["account_fallback"]
    if not isinstance(raw, list):
        raise SubscriptionAccountError(
            f"{where} must be a list of account names, got a {type(raw).__name__} value."
        )
    if account is None:
        raise SubscriptionAccountError(
            f"{where} needs `account` on the same profile: a run moves only off a named account."
        )
    names = tuple(validate_account_name(item, where=where) for item in raw)
    repeated = sorted({n for n in names if names.count(n) > 1})
    if repeated:
        raise SubscriptionAccountError(f"{where} names {repeated} more than once.")
    if account in names:
        raise SubscriptionAccountError(
            f"{where} names {account!r}, the profile's own account; list only the accounts a "
            "run moves to."
        )
    return names


_MCP_KEY = "mcp"


def _parse_profile_mcp(name: str, frontmatter: dict) -> str | None:
    """Read the profile MCP policy without silently ignoring an invalid declaration."""
    if _MCP_KEY not in frontmatter:
        return None
    raw = frontmatter[_MCP_KEY]
    if isinstance(raw, str) and raw == MCP_NONE:
        return raw
    raise ConfigurationError(f"agent profile {name!r}: mcp must be 'none'")


def _parse_profile_scratch(name: str, frontmatter: dict) -> str | None:
    """Read the profile's per-run scratch request: ``true`` -> 'remove', ``keep`` -> 'keep'.

    Absent or ``false`` asks for none. Any other value is refused: a scratch request read as
    absent would leave a read-only agent without the directory it was declared to have.
    """
    if "scratch" not in frontmatter:
        return None
    raw = frontmatter["scratch"]
    if raw is False:
        return None
    if raw is True:
        return "remove"
    if raw == "keep":
        return "keep"
    raise ConfigurationError(
        f"agent profile {name!r}: scratch must be true, false or keep, not {raw!r}"
    )


# The deepest nesting of collections a profile's frontmatter may have. The YAML loaders
# recurse at least once per level, so whether a deeper block reads depends on the
# interpreter's recursion limit; a block within the bound reads at the default limit.
_MAX_FRONTMATTER_DEPTH = 64


# Includes transitive merge-source visits and entries copied into each destination mapping.
# A reference used twice is charged twice. Ordinary document entries have no merge cost.
_MAX_PROFILE_MERGE_WORK = 65_536


def _profile_collections(root: Any) -> Iterator[Any]:
    """Visit each written collection once, including collections reached through aliases."""
    import yaml

    pending = [root]
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        if not isinstance(node, yaml.CollectionNode) or id(node) in seen:
            continue
        seen.add(id(node))
        yield node
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                pending.extend((key, value))
        else:
            pending.extend(node.value)


def _check_profile_merge_work(name: str, root: Any) -> None:
    """Bound flattening before construction, counting even merges whose sources are empty."""
    import yaml

    refusal = (
        f"agent profile {name!r}: frontmatter YAML merge expansion exceeds "
        f"the {_MAX_PROFILE_MERGE_WORK}-unit limit; simplify its merged settings"
    )
    # Each edge is a use, including repeat mentions of the same source. Only mappings
    # participating in merges need counters; unrelated keys/values are traversed once.
    users: dict[Any, list[Any]] = {}
    remaining: dict[Any, int] = {}
    widths: dict[Any, int] = {}
    visits: dict[Any, int] = {}
    work = 0
    for node in _profile_collections(root):
        if not isinstance(node, yaml.MappingNode):
            continue
        for key, value in node.value:
            if key.tag != "tag:yaml.org,2002:merge":
                continue
            widths[node] = widths.get(node, len(node.value)) - 1
            sources = value.value if isinstance(value, yaml.SequenceNode) else (value,)
            work += len(sources)
            if work > _MAX_PROFILE_MERGE_WORK:
                raise ConfigurationError(refusal)
            for source in sources:
                if isinstance(source, yaml.MappingNode):
                    users.setdefault(source, []).append(node)
                    remaining[node] = remaining.get(node, 0) + 1
    # Resolve source mappings before parents. Every destination pays its inherited entry
    # count and the visits inherited from each source. Large totals stop at the first
    # over-budget contribution, before allocating or enumerating the expanded entries.
    visits.update(remaining)
    ready = [node for node in users if node not in remaining]
    while ready:
        source = ready.pop()
        width = widths.get(source, len(source.value))
        inherited_visits = visits.get(source, 0)
        for parent in users.get(source, ()):
            work += width + inherited_visits
            if work > _MAX_PROFILE_MERGE_WORK:
                raise ConfigurationError(refusal)
            widths[parent] += width
            visits[parent] += inherited_visits
            remaining[parent] -= 1
            if not remaining[parent]:
                del remaining[parent]
                ready.append(parent)
    if remaining:
        # Cycles through merge edges have no finite transitive cost. A regular value
        # alias (including a recursive value) adds no such edge.
        raise ConfigurationError(refusal)


def _load_profile_yaml(name: str, block: str) -> tuple[Any, Any]:
    """Keep the original keys for policy checks: SafeLoader flattens its input in place."""
    import yaml

    from lionhub.orchestration.frontmatter import _load_frontmatter_yaml

    try:
        root = yaml.compose(block, Loader=yaml.SafeLoader)
    except ValueError as exc:
        # Scanner errors such as an out-of-range Unicode escape used to reach the
        # same normalization in _load_frontmatter_yaml before this separate compose.
        raise yaml.YAMLError(f"frontmatter contains an invalid YAML scalar: {exc}") from exc
    _check_profile_merge_work(name, root)
    return _load_frontmatter_yaml(block), root


def _frontmatter_structure(root: Any) -> tuple[int, bool]:
    """The written collection depth and whether any mapping has an MCP key.

    Depth is read from where each node is written, by how many other collections' text
    encloses its own, never from the edges between nodes: an alias edge can reach a deeply
    written node from a shallow one, and the loaders recurse along the written nesting.
    Computed without recursion.
    """
    import yaml

    spans: list[tuple[int, int]] = []
    has_mcp_key = False
    for node in _profile_collections(root):
        spans.append((node.start_mark.index, node.end_mark.index))
        if isinstance(node, yaml.MappingNode):
            has_mcp_key |= any(_is_mcp_node_key(key) for key, _ in node.value)
    # Enclosing spans come first: by start, and the longer of two that start together.
    spans.sort(key=lambda span: (span[0], -span[1]))
    deepest = 0
    open_ends: list[int] = []
    for start, end in spans:
        while open_ends and open_ends[-1] <= start:
            open_ends.pop()
        open_ends.append(end)
        deepest = max(deepest, len(open_ends))
    return deepest, has_mcp_key


def _token_depth(tokens: list[Any]) -> int:
    """The deepest nesting of block and flow collections that *tokens* open."""
    import yaml

    opening = (
        yaml.BlockMappingStartToken,
        yaml.BlockSequenceStartToken,
        yaml.FlowMappingStartToken,
        yaml.FlowSequenceStartToken,
    )
    closing = (yaml.BlockEndToken, yaml.FlowMappingEndToken, yaml.FlowSequenceEndToken)
    depth = deepest = 0
    stack: list[type] = []
    after_mapping_indicator = False
    for token in tokens:
        current = stack[-1] if stack else None
        # PyYAML emits no collection-start/end tokens for an indentless sequence.
        # The next key, value or end of its owning mapping closes that sequence.
        if current is yaml.BlockEntryToken and isinstance(
            token, (yaml.KeyToken, yaml.ValueToken, yaml.BlockEndToken)
        ):
            stack.pop()
            depth -= 1
        starts_indentless = (
            isinstance(token, yaml.BlockEntryToken)
            and after_mapping_indicator
            and current is yaml.BlockMappingStartToken
        )
        if isinstance(token, opening) or starts_indentless:
            stack.append(type(token))
            depth += 1
            deepest = max(deepest, depth)
        elif isinstance(token, closing):
            # A scanner can emit unmatched closers on a parser-error recovery path.
            if stack:
                stack.pop()
            depth -= 1
        # An anchor or tag may sit between the mapping indicator and the first item.
        if not isinstance(token, (yaml.AnchorToken, yaml.TagToken)):
            after_mapping_indicator = isinstance(token, (yaml.KeyToken, yaml.ValueToken))
    return deepest


def _malformed_opener_span(text: str) -> str | None:
    """The text a first line that starts with ``---`` but is not a bare ``---`` leaves unread.

    The frontmatter readers take no settings from such a file. The span runs from after the
    three dashes up to the second bare ``---`` line, so it holds both the block that line
    seems to open and the block after the first bare ``---``; with fewer than two bare
    ``---`` lines it runs to the end. ``None`` when the file does not open that way.
    """
    from lionhub.orchestration.frontmatter import _FM_SPLIT

    if not text.startswith("---") or _FM_SPLIT.match(text) is not None:
        return None
    delimiters = _FM_SPLIT.finditer(text)
    next(delimiters, None)
    second = next(delimiters, None)
    return text[3 : len(text) if second is None else second.start()]


def _mentions_unread_profile_key(
    block: str, key: str, *, unescaped: str | None = None, key_lines_only: bool = False
) -> bool:
    """Look for a setting in unreadable text with its existing recovery rules."""
    from lionhub.orchestration.frontmatter import _with_unescaped_scalars

    if key_lines_only:
        # After prompt text only a declaration at the start of a line counts.
        return (
            re.search(
                rf"""^[ \t]*["']?{re.escape(key)}["']?[ \t]*:""",
                _with_unescaped_scalars(block),
                re.M,
            )
            is not None
        )
    if key == _MCP_KEY:
        # The MCP setting refuses any undecodable spelling, even in a value or comment.
        return key in block.lower() or "\\" in block
    return key in (unescaped if unescaped is not None else _with_unescaped_scalars(block))


def _profile_tokens_have_key(block: str, key: str) -> bool:
    import yaml

    # An unclosed frontmatter block can itself be readable YAML. Preserve
    # its existing key-token behavior, including anchors and aliases.
    try:
        tokens = list(yaml.scan(block, Loader=yaml.SafeLoader))
    except yaml.YAMLError:
        return False
    if _token_depth(tokens) > _MAX_FRONTMATTER_DEPTH:
        # Deeper than the bound reads as unreadable, at any recursion limit.
        return _mentions_unread_profile_key(block, key)
    anchors: dict[str, str] = {}
    expecting_key = False
    pending_anchor = None
    for token in tokens:
        if isinstance(token, yaml.AnchorToken):
            pending_anchor = token.value
        elif pending_anchor is not None and isinstance(token, yaml.ScalarToken):
            anchors[pending_anchor] = token.value
            pending_anchor = None
        elif pending_anchor is not None and not isinstance(token, yaml.TagToken):
            pending_anchor = None
        if isinstance(token, yaml.KeyToken):
            expecting_key = True
        elif expecting_key and isinstance(token, yaml.ScalarToken):
            expecting_key = False
            if token.value == key:
                return True
        elif expecting_key and isinstance(token, yaml.AliasToken):
            expecting_key = False
            if anchors.get(token.value) == key:
                return True
        elif expecting_key and not isinstance(token, (yaml.TagToken, yaml.AnchorToken)):
            expecting_key = False
    return False


def _is_mcp_node_key(key: Any) -> bool:
    import yaml

    return isinstance(key, yaml.ScalarNode) and key.value == _MCP_KEY


def _mcp_declarations(root: Any) -> int:
    """Count up to two declarations reaching the top mapping, including repeated aliases."""
    import yaml

    memo: dict[int, int] = {}
    active: set[int] = set()

    def count(node: Any) -> tuple[int, bool]:
        if not isinstance(node, yaml.MappingNode):
            return 0, True
        identity = id(node)
        if identity in active:
            # This return depends on the current path. Never cache a count that uses it.
            return 0, False
        if identity in memo:
            return memo[identity], True
        active.add(identity)
        total = 0
        complete = True
        for key, value in node.value:
            if key.tag == "tag:yaml.org,2002:merge":
                sources = value.value if isinstance(value, yaml.SequenceNode) else [value]
                for source in sources:
                    subtotal, independent = count(source)
                    total += subtotal
                    complete = complete and independent
            elif _is_mcp_node_key(key):
                total += 1
        active.remove(identity)
        total = min(2, total)
        if complete:
            memo[identity] = total
        return total, complete

    return count(root)[0]


def _check_profile_mcp_frontmatter(name: str, text: str) -> tuple[dict, str, Any] | None:
    """Validate the MCP declaration and return an already-read nonempty leading mapping."""
    if not text.startswith("---"):
        return

    import yaml

    from lionhub.orchestration.frontmatter import _FM_SPLIT

    malformed = _malformed_opener_span(text)
    parts = _FM_SPLIT.split(text.strip(), maxsplit=2)
    if malformed is not None or len(parts) < 3:
        block = text[3:] if malformed is None else malformed
        reads, _ = _read_profile_settings(name, block)
        sensitive = (
            _profile_tokens_have_key(block, _MCP_KEY)
            if reads
            else _mentions_unread_profile_key(block, _MCP_KEY)
        )
        if sensitive and malformed is not None:
            raise ConfigurationError(
                f"agent profile {name!r}: frontmatter with mcp text or a backslash opens "
                "with a line that is not a bare ---; put --- alone on the first line"
            )
        if sensitive:
            raise ConfigurationError(
                f"agent profile {name!r}: frontmatter with mcp text or a backslash has no "
                "closing ---; add a closing --- after the settings or remove the opening ---"
            )
        return
    block = parts[1]
    try:
        # Check construction as well as syntax: an unsupported YAML tag can
        # otherwise make the ordinary frontmatter reader discard the block.
        document, root = _load_profile_yaml(name, block)
        depth, has_mcp_key = _frontmatter_structure(root)
        too_deep = depth > _MAX_FRONTMATTER_DEPTH
    except RecursionError:
        # The loaders recurse once per level, so the stack ran out either on a block nested
        # past what it allows or in a caller already deep in its own stack. The scanner does
        # not recurse, so its count tells the two apart; only the first is this refusal.
        try:
            written = _token_depth(list(yaml.scan(block, Loader=yaml.SafeLoader)))
        except yaml.YAMLError:
            written = 0
        if written <= _MAX_FRONTMATTER_DEPTH:
            raise
        too_deep = True
    except yaml.YAMLError:
        if _mentions_unread_profile_key(block, _MCP_KEY):
            raise ConfigurationError(
                f"agent profile {name!r}: frontmatter could not be parsed (invalid YAML); "
                "it mentions mcp or contains a backslash; fix the YAML to proceed"
            ) from None
        return
    if too_deep:
        # Refused whatever it holds. Past the bound, whether the loaders can read the
        # block depends on the interpreter's recursion limit, so the same profile would
        # be refused in one process and have its mcp setting read in another.
        raise ConfigurationError(
            f"agent profile {name!r}: frontmatter nests deeper than "
            f"{_MAX_FRONTMATTER_DEPTH} levels; flatten its settings to proceed"
        )

    # A profile frontmatter must be a mapping. Other YAML shapes are normally
    # ignored, but ignoring one that contains this policy could remove it.
    if not isinstance(root, yaml.MappingNode) and has_mcp_key:
        raise ConfigurationError(f"agent profile {name!r}: mcp frontmatter is invalid or repeated")

    count = _mcp_declarations(root)
    if count > 1:
        raise ConfigurationError(f"agent profile {name!r}: mcp frontmatter is invalid or repeated")
    if not count and has_mcp_key:
        # A nested mcp key reads as a policy to whoever wrote it, but only a top-level
        # declaration sets one, so loading the profile would launch with every MCP server.
        raise ConfigurationError(
            f"agent profile {name!r}: mcp is nested inside another setting, where it does "
            "not set the profile's MCP policy; declare mcp at the top level"
        )
    if isinstance(document, dict) and document:
        return document, parts[2].strip(), root
    return None


_CONTAIN_KEY = "contain_user_settings"
_CONTAIN_ACCOUNT_KEY = "contain_account_integrations"
_CONTAINMENT_KEYS = (_CONTAIN_KEY, _CONTAIN_ACCOUNT_KEY)
# A line that sets the flag as a key, in a mapping or a list item, quoted or not.
_FLAG_KEY_LINE = re.compile(
    rf"^[ \t]*(?:-[ \t]+)*[\"']?({'|'.join(_CONTAINMENT_KEYS)})[\"']?[ \t]*:", re.M
)
# The profile keys that limit what a child may do; a profile that names one and cannot be read
# is refused, since running it without them would widen the child's reads, writes or tools.
_READ_LIMIT_KEYS = ("deny_read", "read_roots", "read_only", "no_access")
_LIGHT_WORKLOAD_LINE = re.compile(
    r"""^(?:workload|"workload"|'workload')[ \t]*:[ \t]+(?:light|"light"|'light')"""
    r"(?:[ \t]+(?:#[^\r\n]*)?)?\r?$",
    re.M,
)
_DASHES = re.compile(r"-{3,}")
_TOOL_FIELD = "(?:" + "|".join(_PROFILE_TOOL_FIELDS) + ")"
_KEY_PROPERTIES = r"(?:[&!][^\s]*[ \t]+)*"
# A line that sets a tool field as a key: in a mapping or a list item, quoted or not, with an
# anchor or tag, as an explicit ``?`` key, or as a key of a flow mapping opened on that line.
_TOOL_KEY_LINE = re.compile(
    rf"^[ \t]*(?:-[ \t]+)*{_KEY_PROPERTIES}[\"']?{_TOOL_FIELD}[\"']?[ \t]*:"
    rf"|^[ \t]*(?:-[ \t]+)*\?[ \t]+{_KEY_PROPERTIES}[\"']?{_TOOL_FIELD}\b"
    rf"|\{{(?:[^{{}}\n]*,)?[ \t]*(?:\?[ \t]+)?{_KEY_PROPERTIES}[\"']?{_TOOL_FIELD}[\"']?[ \t]*:",
    re.M,
)
# A line that sets model or effort as a key, in the same shapes as a tool field: a mapping
# or a list item, quoted or not, with an anchor or tag, as an explicit ``?`` key, or as a key
# of a flow mapping opened on that line. Each alternative captures the key it found.
_MODEL_KEY_LINE = re.compile(
    rf"^[ \t]*(?:-[ \t]+)*{_KEY_PROPERTIES}[\"']?(model|effort)[\"']?[ \t]*:"
    rf"|^[ \t]*(?:-[ \t]+)*\?[ \t]+{_KEY_PROPERTIES}[\"']?(model|effort)\b"
    rf"|\{{(?:[^{{}}\n]*,)?[ \t]*(?:\?[ \t]+)?{_KEY_PROPERTIES}[\"']?(model|effort)[\"']?[ \t]*:",
    re.M,
)


def _model_keys(block: str) -> set[str]:
    """Return the model and effort keys that lines of ``block`` set."""
    return {key for match in _MODEL_KEY_LINE.finditer(block) for key in match.groups() if key}


# The profile keys that choose the sign-in a leg runs on; a profile that names one and cannot be
# read is refused, since running it without them would put the leg on this machine's own login.
_ACCOUNT_KEYS = ("account", "codex_home")
# A line that sets account or codex_home as a key, in the same shapes as model and effort.
_ACCOUNT_KEY_LINE = re.compile(
    rf"^[ \t]*(?:-[ \t]+)*{_KEY_PROPERTIES}[\"']?(account|codex_home)[\"']?[ \t]*:"
    rf"|^[ \t]*(?:-[ \t]+)*\?[ \t]+{_KEY_PROPERTIES}[\"']?(account|codex_home)\b"
    rf"|\{{(?:[^{{}}\n]*,)?[ \t]*(?:\?[ \t]+)?{_KEY_PROPERTIES}[\"']?(account|codex_home)[\"']?[ \t]*:",
    re.M,
)
# A mention of either key as a word of its own, so ``account_connectors`` and
# ``contain_account_integrations`` do not count.
_ACCOUNT_KEY_WORD = re.compile(r"\b(account|codex_home)\b")


def _account_keys(block: str) -> set[str]:
    """Return the account and codex_home keys that lines of ``block`` set."""
    return {key for match in _ACCOUNT_KEY_LINE.finditer(block) for key in match.groups() if key}


_READ_LIMIT_KEY = "(" + "|".join(_READ_LIMIT_KEYS) + ")"
# A line that sets a read limit as a key, in the same shapes as a tool field: a mapping or a
# list item, quoted or not, with an anchor or tag, as an explicit ``?`` key, or as a key of a
# flow mapping opened on that line. Each alternative captures the key it found.
_READ_LIMIT_KEY_LINE = re.compile(
    rf"^[ \t]*(?:-[ \t]+)*{_KEY_PROPERTIES}[\"']?{_READ_LIMIT_KEY}[\"']?[ \t]*:"
    rf"|^[ \t]*(?:-[ \t]+)*\?[ \t]+{_KEY_PROPERTIES}[\"']?{_READ_LIMIT_KEY}\b"
    rf"|\{{(?:[^{{}}\n]*,)?[ \t]*(?:\?[ \t]+)?{_KEY_PROPERTIES}[\"']?{_READ_LIMIT_KEY}[\"']?[ \t]*:",
    re.M,
)


def _read_limit_keys(block: str) -> list[str]:
    """Return the read-limit keys that lines of ``block`` set, in the order they appear."""
    return [key for match in _READ_LIMIT_KEY_LINE.finditer(block) for key in match.groups() if key]


def _contain_flag_values(block: str, *, root: Any = None) -> list[Any]:
    """The value each top-level ``contain_user_settings`` key of *block*, a frontmatter block
    that reads as YAML, gives the flag. Keys are found on the parsed nodes, so a quoted key, an
    indented block, ``? contain_user_settings`` and a merge key all count; an explicit key wins
    over a merged one, as it does in YAML. A boolean spelled other than ``true`` or ``false``,
    such as ``off`` or ``no``, keeps its spelling, which reads as neither and so contains."""
    import yaml

    def value_nodes(node: Any, seen: set[int]) -> list[Any]:
        if id(node) in seen or not isinstance(node, yaml.MappingNode):
            return []
        seen.add(id(node))
        explicit: list[Any] = []
        merged: list[Any] = []
        for key, value in node.value:
            if key.tag == "tag:yaml.org,2002:merge":
                sources = value.value if isinstance(value, yaml.SequenceNode) else [value]
                for source in sources:
                    merged.extend(value_nodes(source, seen))
            elif isinstance(key, yaml.ScalarNode) and key.value == _CONTAIN_KEY:
                explicit.append(value)
        return explicit or merged

    loader = yaml.SafeLoader(block if root is None else "")
    try:
        values: list[Any] = []
        for node in value_nodes(loader.get_single_node() if root is None else root, set()):
            if (
                isinstance(node, yaml.ScalarNode)
                and node.tag == "tag:yaml.org,2002:bool"
                and node.value.lower() not in ("true", "false")
            ):
                values.append(node.value)
            else:
                values.append(loader.construct_object(node, deep=True))
        return values
    finally:
        loader.dispose()


def _contain_flag_of(values: list[Any]) -> Any:
    """The flag several keys give it: a key turning containment off loses to any other, so
    it is off only when every one reads false."""
    return next((value for value in values if value is not False), False)


def _keys_like_the_contain_flag(document: Any) -> list[str]:
    """The keys of a parsed frontmatter, at any depth, that read as ``contain_user_settings``
    once case and dashes are set aside, each named by its path. Asked of a frontmatter no
    top-level key of which sets the flag, every one it names is a key that does not."""
    found: list[str] = []
    seen: set[int] = set()

    def walk(node: Any, path: str) -> None:
        if id(node) in seen or not isinstance(node, (dict, list)):
            return
        seen.add(id(node))
        if isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{path}[{index}]")
            return
        for key, value in node.items():
            where = f"{path}.{key}" if path else str(key)
            if isinstance(key, str) and key.casefold().replace("-", "_") == _CONTAIN_KEY:
                found.append(where)
            walk(value, where)

    walk(document, "")
    return found


def _profile_line_offset(text: str, end: int) -> int:
    """Count complete splitlines breaks before a source offset."""
    # A frontmatter match may end between the CR and LF of one line break.
    if end and text[end - 1 : end + 1] == "\r\n":
        end -= 1
    # Append a character so splitlines counts the final line even if it is empty.
    return len((text[:end] + " ").splitlines()) - 1


def _profile_body_layout(lines: list[str]) -> tuple[list[int], set[int], int | None]:
    """Locate unfenced rules, fenced lines, and the final unmatched opening fence."""
    delimiters = []
    fenced: set[int] = set()
    fence: str | None = None
    fence_start = 0
    for i, line in enumerate(lines):
        marker = re.match(r" {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence is not None:
            fenced.add(i)
            if (
                marker
                and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence)
                and not marker[2].strip()
            ):
                fence = None
            continue
        if marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
            fence_start = i
            fenced.add(i)
            continue
        if _DASHES.fullmatch(line.rstrip()):
            delimiters.append(i)
    return delimiters, fenced, fence_start if fence is not None else None


def _profile_body_blocks(
    name: str,
    lines: list[str],
    *,
    line_offset: int,
    layout: tuple[list[int], set[int], int | None] | None = None,
) -> Iterator[tuple[int, str]]:
    """Yield unfenced spans and diagnose settings inside the final unmatched fence."""
    delimiters, fenced, unmatched = _profile_body_layout(lines) if layout is None else layout
    # A rule in the prompt must not hide a declaration, so inspect every span.
    # Blank fenced lines so the offsets of the remaining content stay intact.
    for opening, end in pairwise([*delimiters, len(lines)]):
        yield opening, "\n".join("" if i in fenced else lines[i] for i in range(opening + 1, end))
    if unmatched is not None:
        _warn_unclosed_fence_tool_settings(name, lines, unmatched, line_offset=line_offset)


def _read_profile_settings(name: str, block: str) -> tuple[bool, Any]:
    import yaml

    try:
        document, _ = _load_profile_yaml(name, block)
        return True, document
    except (yaml.YAMLError, RecursionError):
        return False, None


def _sequence_leaves(
    root: Any, sequence_type: type, children: Callable[[Any], Iterable[Any]]
) -> Iterator[Any]:
    """Follow YAML sequence items, stopping at mapping values and repeated aliases."""
    pending = [root]
    seen = set()
    while pending:
        item = pending.pop()
        identity = id(item)
        if identity in seen:
            continue
        seen.add(identity)
        if isinstance(item, sequence_type):
            pending.extend(children(item))
        else:
            yield item


def _tool_setting_location(
    block: str, document: Any, fields: tuple[str, ...], *, require_list: bool = False
) -> tuple[int, int, str] | None:
    declared = set()
    for mapping in _sequence_leaves(document, list, iter):
        if isinstance(mapping, dict):
            declared.update(
                key
                for key in fields
                if key in mapping and (not require_list or isinstance(mapping[key], list))
            )
    if not declared:
        return None

    import yaml

    # Inspect marks only after detecting a declaration in the safe-loaded value.
    # Flatten the same YAML merges to find where each effective key was written.
    loader = yaml.SafeLoader(block)
    try:
        node = loader.get_single_node()
        locations: list[tuple[int, int, str]] = []
        for mapping in _sequence_leaves(node, yaml.SequenceNode, lambda seq: seq.value):
            if isinstance(mapping, yaml.MappingNode):
                loader.flatten_mapping(mapping)
                effective = {
                    key.value: (key, value)
                    for key, value in mapping.value
                    if isinstance(key, yaml.ScalarNode)
                    and key.tag == "tag:yaml.org,2002:str"
                    and key.value in declared
                }
                locations.extend(
                    (key.start_mark.line, key.start_mark.column, key.value)
                    for key, value in effective.values()
                    if not require_list or isinstance(value, yaml.SequenceNode)
                )
    finally:
        loader.dispose()
    return min(locations)


def _warn_unclosed_fence_tool_settings(
    name: str, lines: list[str], fence_start: int, *, line_offset: int
) -> None:
    rules = [i for i in range(fence_start + 1, len(lines)) if lines[i].rstrip() == "---"]
    for opening, end in pairwise(rules):
        block = "\n".join(lines[opening + 1 : end])
        reads, document = _read_profile_settings(name, block)
        if reads and (
            location := _tool_setting_location(
                block, document, _PROFILE_TOOL_FIELDS, require_list=True
            )
        ):
            from lionhub.orchestration.console import warn

            line = line_offset + opening + location[0] + 2
            warn(
                f"agent profile {name!r}: tool settings on line {line} are inside an unclosed "
                "code fence and have no effect. Move intended settings to the leading "
                "frontmatter or close the example fence."
            )
            return


def _refuse_readable_tool_settings(
    name: str, block: str, document: Any, *, line_offset: int, misplaced: bool = False
) -> None:
    fields = tuple(_HYPHENATED_TOOL_FIELDS)
    if misplaced:
        fields += _PROFILE_TOOL_FIELDS
    location = _tool_setting_location(block, document, fields)
    if location is None:
        return
    offset, _, key = location
    line = line_offset + offset + 1
    if supported := _HYPHENATED_TOOL_FIELDS.get(key):
        raise ConfigurationError(
            f"agent profile {name!r}: {key!r} on line {line} is unsupported; use {supported!r}"
        )
    raise ConfigurationError(
        f"agent profile {name!r}: the --- block on line {line_offset} has a "
        f"{key} declaration on line {line} outside the leading frontmatter; "
        "move the setting to the leading frontmatter at the top of the file"
    )


def _check_readable_profile_settings(
    name: str, text: str, frontmatter: dict[str, Any], *, line_offset: int
) -> str:
    """Check the leading declaration names and the body, returning the leading source."""
    from lionhub.agent.child_sandbox import _ProfileReadRuleError
    from lionhub.orchestration.frontmatter import _FM_SPLIT, _with_unescaped_scalars

    text = text.strip()
    delimiters = _FM_SPLIT.finditer(text)
    opening, closing = next(delimiters), next(delimiters)
    source = text[opening.end() : closing.start()]
    _refuse_readable_tool_settings(
        name,
        source,
        frontmatter,
        line_offset=line_offset + _profile_line_offset(text, opening.end()),
    )
    body_line_offset = line_offset + _profile_line_offset(text, closing.end())
    for opening_line, block in _profile_body_blocks(
        name, text[closing.end() :].splitlines(), line_offset=body_line_offset
    ):
        if keys := _read_limit_keys(_with_unescaped_scalars(block)):
            # Read as prompt text, a deny_read here would deny nothing, read_roots would leave
            # reads unrestricted, read_only would leave the working directory writable, and
            # no_access would leave the tools on.
            raise _ProfileReadRuleError(
                f"agent profile {name!r}: the --- block on line "
                f"{body_line_offset + opening_line + 1} sets {keys[0]} outside the "
                "leading frontmatter, where it would be ignored; move it to the top of the file"
            )
        reads, document = _read_profile_settings(name, block)
        if reads:
            _refuse_readable_tool_settings(
                name,
                block,
                document,
                line_offset=body_line_offset + opening_line + 1,
                misplaced=True,
            )
    return source


def _settings_of_unread_frontmatter(name: str, text: str, *, line_offset: int) -> dict[str, Any]:
    """Retain containment and refuse discarded tool, deny_read, model and effort settings.

    A containment flag in a readable mapping, or a mention in an unreadable block,
    enables the corresponding containment. The light workload also restricts the
    worker, so keep it when a readable mapping sets it or an unreadable block has
    a top-level line declaring it. Empty blocks have no settings to lose. A block
    after prompt text that declares containment or tool settings raises with its opening line.
    After a first line that starts with ``---`` but is not a bare ``---``, the text through
    the second bare ``---`` is the unreadable block.
    """
    import yaml

    from lionhub.agent.child_sandbox import _ProfileReadRuleError
    from lionhub.orchestration.console import warn
    from lionhub.orchestration.frontmatter import (
        _FM_SPLIT,
        _with_unescaped_scalars,
        parse_frontmatter_strict,
    )

    # Every check below that reads unread text by spelling also reads it with its
    # double-quoted scalars unescaped, so a key such as "\x74ools" is found.
    def containment_settings(block: str, document: Any) -> dict[str, Any]:
        if isinstance(document, dict):
            settings = dict.fromkeys((key for key in _CONTAINMENT_KEYS if key in document), True)
            light = document.get("workload") == "light"
        else:
            unescaped = _with_unescaped_scalars(block)
            settings = dict.fromkeys(
                (
                    key
                    for key in _CONTAINMENT_KEYS
                    if _mentions_unread_profile_key(block, key, unescaped=unescaped)
                ),
                True,
            )
            light = _LIGHT_WORKLOAD_LINE.search(unescaped) is not None
        if light:
            settings["workload"] = "light"
        return settings

    def refuse_unread_tool_settings(block: str, *, key_lines_only: bool = False) -> None:
        """Refuse an unreadable block that may set tool fields.

        A block that opens the file is the profile's frontmatter, so even a tool mention in a
        value refuses: its settings cannot be read. A span after prompt text may be ordinary
        markdown, so there only a line that sets a tool field as a key refuses.
        """
        block = _with_unescaped_scalars(block)
        if _TOOL_KEY_LINE.search(block) if key_lines_only else "tools" in block:
            raise ConfigurationError(
                f"agent profile {name!r}: tool settings could not be read; "
                "fix the frontmatter to proceed"
            )

    def refuse_unread_deny_read(block: str, *, key_lines_only: bool = False) -> None:
        """Refuse a block whose deny_read cannot be applied.

        Ignoring it would let the child read what the profile denies, so a block that opens
        the file refuses on any mention, and a span after prompt text on a line that sets it
        as a key.
        """
        block = _with_unescaped_scalars(block)
        if key_lines_only:
            key = next(iter(_read_limit_keys(block)), None)
        else:
            key = next((k for k in _READ_LIMIT_KEYS if k in block), None)
        if key == "deny_read":
            raise _ProfileReadRuleError(
                f"agent profile {name!r}: deny_read could not be read, and the child would "
                "read what it denies; fix the frontmatter to proceed"
            )
        if key == "read_only":
            raise _ProfileReadRuleError(
                f"agent profile {name!r}: read_only could not be read, and the child would "
                "write its working directory; fix the frontmatter to proceed"
            )
        if key == "no_access":
            raise _ProfileReadRuleError(
                f"agent profile {name!r}: no_access could not be read, and the child would "
                "have its tools; fix the frontmatter to proceed"
            )
        if key is not None:
            raise _ProfileReadRuleError(
                f"agent profile {name!r}: read_roots could not be read, and the child would "
                "read outside its roots; fix the frontmatter to proceed"
            )

    def refuse_unread_model_settings(block: str, *, key_lines_only: bool = False) -> None:
        """Refuse a frontmatter whose model or effort cannot be read.

        Ignoring it would run the worker on the default model and effort rather than the
        ones the profile names, so a block that opens the file refuses on any mention, and
        a hidden one on a line that sets either as a key, as for tools and deny_read.
        """
        block = _with_unescaped_scalars(block)
        if key_lines_only:
            found = _model_keys(block)
        else:
            found = {key for key in ("model", "effort") if key in block}
        if named := [key for key in ("model", "effort") if key in found]:
            raise ConfigurationError(
                f"agent profile {name!r}: {' and '.join(named)} could not be read, and the "
                "worker would run on the defaults; fix the frontmatter to proceed"
            )

    def refuse_unread_account_settings(block: str, *, key_lines_only: bool = False) -> None:
        """Refuse a frontmatter whose account or codex_home cannot be read.

        Ignoring it would run the worker on this machine's own login rather than the account
        the profile names, so a block that opens the file refuses on any mention of either as a
        word, and a hidden one on a line that sets either as a key, as for model and effort.
        """
        block = _with_unescaped_scalars(block)
        if key_lines_only:
            found = _account_keys(block)
        else:
            found = set(_ACCOUNT_KEY_WORD.findall(block))
        if named := [key for key in _ACCOUNT_KEYS if key in found]:
            raise ConfigurationError(
                f"agent profile {name!r}: {' and '.join(named)} could not be read, and the "
                "worker would run on this machine's own login; fix the frontmatter to proceed"
            )

    def refuse_misplaced_tools(block: str, reads: bool, document: Any, opening: int) -> None:
        if reads:
            _refuse_readable_tool_settings(
                name, block, document, line_offset=line_offset + opening + 1, misplaced=True
            )
        else:
            refuse_unread_tool_settings(block, key_lines_only=True)

    def refuse_misplaced_mcp(block: str, reads: bool, document: Any, line: int) -> None:
        if (reads and isinstance(document, dict) and _MCP_KEY in document) or (
            not reads and _mentions_unread_profile_key(block, _MCP_KEY, key_lines_only=True)
        ):
            raise ConfigurationError(
                f"agent profile {name!r}: the --- block on line {line} follows prompt text "
                "and its mcp declaration would be ignored; move the block to the top"
            )

    def refuse_misplaced_settings(block: str, opening: int) -> None:
        reads, document = _read_profile_settings(name, block)
        refuse_misplaced_mcp(block, reads, document, opening + 1)
        unescaped = _with_unescaped_scalars(block)
        declared = (
            set(_FLAG_KEY_LINE.findall(unescaped))
            | set(_read_limit_keys(unescaped))
            | _model_keys(unescaped)
            | _account_keys(unescaped)
        )
        refuse_misplaced_tools(block, reads, document, opening)
        if not reads or isinstance(document, dict):
            declared.update(containment_settings(block, document))
        if declared:
            keys = ", ".join(sorted(declared))
            # A read limit among the keys makes this a refusal about it, whatever else is named.
            refusal = (
                _ProfileReadRuleError
                if declared.intersection(_READ_LIMIT_KEYS)
                else ConfigurationError
            )
            raise refusal(
                f"agent profile {name!r}: the --- block on line {opening + 1} follows "
                f"text on lines of its own, so its {keys} declaration "
                "would be ignored; move the block to the top of the file"
            )

    if text.startswith("---"):
        try:
            parse_frontmatter_strict(text)
        except yaml.YAMLError as exc:
            reason = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        else:
            _check_readable_profile_settings(name, text, {}, line_offset=line_offset)
            return {}
        block = _malformed_opener_span(text)
        if block is None:
            parts = _FM_SPLIT.split(text, maxsplit=2)
            # An unclosed block runs to the end, since where it was meant to end is not known.
            block = parts[1] if len(parts) == 3 else text[3:]
        reads, document = _read_profile_settings(name, block)
        # A block with no settings in it, empty or comments only, has none to lose.
        if reads and document is None:
            return {}
        refuse_unread_tool_settings(block)
        refuse_unread_deny_read(block)
        refuse_unread_model_settings(block)
        refuse_unread_account_settings(block)
        settings = containment_settings(block, document)
        if _mentions_unread_profile_key(block, _CONTAIN_KEY):
            # Keep containment for mentions in an unclosed user-settings block.
            settings[_CONTAIN_KEY] = True
        what = f"its frontmatter does not read as YAML settings ({reason})"
    else:
        lines = text.splitlines()
        layout = _profile_body_layout(lines)
        delimiters, fenced, unmatched = layout
        if not (lines and 0 not in fenced and lines[0].rstrip().endswith("---")):
            # A block following prompt text cannot configure tools, MCP or containment.
            for opening, block in _profile_body_blocks(
                name, lines, line_offset=line_offset, layout=layout
            ):
                refuse_misplaced_settings(block, opening)
            return {}
        # Text on the line of the opening delimiter hides the block it opens, which runs to
        # the next unfenced ``---`` line or, unclosed, to the end.
        if unmatched is not None:
            _warn_unclosed_fence_tool_settings(name, lines, unmatched, line_offset=line_offset)
        closing = next((i for i in delimiters if lines[i].rstrip() == "---"), None)
        end = len(lines) if closing is None else closing
        block = "\n".join("" if i in fenced else lines[i] for i in range(1, end))
        reads, document = _read_profile_settings(name, block)
        refuse_misplaced_mcp(block, reads, document, 1)
        refuse_misplaced_tools(block, reads, document, 0)
        refuse_unread_deny_read(block, key_lines_only=True)
        refuse_unread_model_settings(block, key_lines_only=True)
        refuse_unread_account_settings(block, key_lines_only=True)
        if closing is not None and closing != delimiters[-1]:
            # The closing rule opens a later span only if another rule bounds it.
            # The final fence has already been checked.
            remaining = [i for i in delimiters if i >= closing]
            for opening, later in _profile_body_blocks(
                name, lines, line_offset=line_offset, layout=(remaining, fenced, None)
            ):
                refuse_misplaced_settings(later, opening)
        if reads and isinstance(document, dict):
            if not document:
                return {}
            settings = containment_settings(block, document)
        elif reads and document is None:
            # Empty or comments only, a block has no settings to lose.
            return {}
        else:
            # A hidden block that reads as a list or a line of text holds no settings, and
            # one that does not read has none to apply: either counts, as a frontmatter
            # that does not read does, when it names the flag anywhere in its text.
            settings = containment_settings(block, document)
            if not settings and (reads or closing is None):
                return {}
        what = "text ahead of the --- on line 1 hides the frontmatter after it"
    flags = sorted(key for key in _CONTAINMENT_KEYS if key in settings)
    retained = (
        "workload 'light' is kept and other settings are ignored"
        if "workload" in settings
        else "every setting in it is ignored"
    )
    warn(
        f"agent profile {name!r}: {what}; {retained}"
        + (f", and its worker is contained, since it names {', '.join(flags)}" if flags else "")
    )
    return settings


def _parse_profile(name: str, text: str) -> AgentProfile:
    from lionhub.agent.child_sandbox import profile_deny_read, profile_read_roots

    original = text
    text = _strip_frontmatter_prefix(original)
    line_offset = _profile_line_offset(original, len(original) - len(text))
    checked = _check_profile_mcp_frontmatter(name, text)
    if checked is None:
        frontmatter, body = _parse_frontmatter(text)
        root = None
    else:
        frontmatter, body, root = checked
    if not frontmatter:
        frontmatter = _settings_of_unread_frontmatter(name, text, line_offset=line_offset)
    else:
        source = _check_readable_profile_settings(name, text, frontmatter, line_offset=line_offset)
        values = _contain_flag_values(source, root=root)
        if len(values) > 1:
            # YAML keeps the last of a repeated key; the flag is off only when every one reads
            # false, so moving a line cannot turn containment off.
            from lionhub.orchestration.console import warn

            warn(
                f"agent profile {name!r}: contain_user_settings is set {len(values)} times; "
                "it is off only when every one reads false"
            )
        if values:
            frontmatter = {**frontmatter, _CONTAIN_KEY: _contain_flag_of(values)}
        elif misplaced := _keys_like_the_contain_flag(frontmatter):
            # A key spelled like the flag, or the flag under another setting, does not set it;
            # say so rather than leave the worker on your settings in silence.
            from lionhub.orchestration.console import warn

            warn(
                f"agent profile {name!r}: contain_user_settings counts only as a top-level key "
                f"spelled exactly so; it is not set by {', '.join(map(repr, misplaced))}, and "
                "its worker is not contained"
            )

    account, codex_home = _parse_profile_account(name, frontmatter)
    lion_system = bool(frontmatter.get("lion_system", True))
    raw_body = body  # always the body as written, before any expansion
    if lion_system:
        from lionagi.session.prompts import LION_SYSTEM_MESSAGE

        expanded = LION_SYSTEM_MESSAGE.strip() + "\n\n" + body
    else:
        expanded = body

    return AgentProfile(
        name=name,
        system_prompt=expanded,
        raw_body=raw_body,
        model=frontmatter.get("model"),
        effort=frontmatter.get("effort"),
        yolo=bool(frontmatter.get("yolo", False)),
        bypass=bool(frontmatter.get("bypass", False)),
        fast_mode=bool(frontmatter.get("fast_mode", False)),
        lion_system=lion_system,
        khive_injection=frontmatter.get("khive_injection"),
        artifact_defaults=frontmatter.get("artifact_defaults"),
        timeout=_parse_profile_timeout(name, frontmatter.get("timeout")),
        resume_on_timeout=_parse_profile_resume_on_timeout(
            name, frontmatter.get("resume_on_timeout")
        ),
        contain_account_integrations=_parse_profile_contain_account_integrations(
            name, frontmatter.get("contain_account_integrations")
        ),
        account_connectors=_parse_profile_account_connectors(
            name, frontmatter.get("account_connectors")
        ),
        idle_timeout=_parse_profile_timeout(
            name, frontmatter.get("idle_timeout"), field="idle_timeout"
        ),
        workload=_parse_profile_workload(name, frontmatter.get("workload")),
        contain_user_settings=_parse_profile_contain_user_settings(name, frontmatter),
        mcp=_parse_profile_mcp(name, frontmatter),
        account=account,
        codex_home=codex_home,
        scratch=_parse_profile_scratch(name, frontmatter),
        deny_read=profile_deny_read(name, frontmatter.get("deny_read")),
        read_roots=(
            profile_read_roots(name, frontmatter["read_roots"])
            if "read_roots" in frontmatter
            else None
        ),
        read_only=_parse_profile_limit(name, frontmatter, "read_only"),
        no_access=_parse_profile_limit(name, frontmatter, "no_access"),
        require_hooks=_parse_profile_require_hooks(name, frontmatter),
        completion_marker=frontmatter.get("completion_marker"),
        account_fallback=_parse_profile_account_fallback(name, frontmatter, account),
        completion_status=_parse_profile_completion_status(name, frontmatter),
        extra={
            k: v
            for k, v in frontmatter.items()
            if k
            not in (
                "model",
                "effort",
                "yolo",
                "bypass",
                "fast_mode",
                "lion_system",
                "khive_injection",
                "artifact_defaults",
                "timeout",
                "resume_on_timeout",
                "idle_timeout",
                "contain_account_integrations",
                "account_connectors",
                "workload",
                "contain_user_settings",
                "mcp",
                "account",
                "codex_home",
                "scratch",
                "deny_read",
                "read_roots",
                "read_only",
                "no_access",
                "require_hooks",
                "completion_marker",
                "account_fallback",
                "completion_status",
            )
        },
    )
