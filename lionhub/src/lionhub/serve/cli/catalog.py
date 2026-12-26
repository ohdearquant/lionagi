# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Lazy discovery and composition of built-in CLI commands."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from typing import Any

from lionhub.serve.cli.registration import (
    CliBuild,
    CliParserResult,
    CliSeed,
    DuplicateRegistrationError,
    Registration,
    RegistrationContractError,
    RegistrationMarker,
    _read_registration_marker,
)

__all__ = (
    "build_cli_parser",
    "command_exists",
    "iter_cli_seeds",
    "load_cli_command",
    "seed_for",
)


def _cli_seed(name: str, help_text: str, *, aliases: tuple[str, ...] = ()) -> CliSeed:
    return CliSeed(name=name, help=help_text, module=f"lionhub.serve.cli.{name}", aliases=aliases)


# Canonical order for help and registration. Commands owned by other modules name them here.
_CLI_SEEDS: tuple[CliSeed, ...] = (
    _cli_seed("orchestrate", "Multi-agent orchestration patterns.", aliases=("o",)),
    _cli_seed("agent", "Spawn one-shot subagent (blocking); prints final response."),
    CliSeed("casts", "inspect built-in roles and modes", module="lionhub.agent.casts.surfaces"),
    _cli_seed("engine", "Run domain-specific multi-agent engine pipelines."),
    _cli_seed("team", "Team messaging — send/receive between named agents."),
    _cli_seed("studio", "Lion Studio server"),
    _cli_seed("schedule", "Manage lionagi Studio schedules."),
    _cli_seed("remote", "Run agent legs on a remote leg host."),
    _cli_seed("state", "Inspect and migrate lionagi state.db."),
    _cli_seed("invoke", "Track a skill-level orchestration."),
    _cli_seed("kill", "Terminate a running entity (run/session/play/show)."),
    _cli_seed("mirror", "Mirror Claude Code sessions into studio (live)."),
    _cli_seed("monitor", "Observe play/agent/run progress in real-time.", aliases=("mon",)),
    _cli_seed("dispatch", "Inspect and acknowledge durable dispatch_outbox rows."),
    _cli_seed("profile", "Inspect agent profiles and their resolved models."),
    _cli_seed("session", "Run Claude Code or Codex interactively in this terminal under a name."),
    _cli_seed("doctor", "Check the lionagi CLI environment/install for common failure modes."),
    _cli_seed("stats", "Read-only aggregate reporting over lionagi's StateDB."),
    _cli_seed("plugin", "Inspect, trust, and enable/disable LionAGI plugin bundles."),
    _cli_seed("hooks", "Import Claude Code / Codex hook configs; trust imported hook commands."),
    CliSeed(
        "lionagi-dir",
        "Trust a project's .lionagi directory for runs the MCP server starts.",
        module="lionhub.serve.cli.lionagi_dir",
    ),
    CliSeed(
        "handshake",
        "Report the machine-result contract version this build speaks.",
        module="lionhub.serve.cli.machine",
    ),
    CliSeed(
        "runs", "List recorded runs and what each one wrote.", module="lionhub.serve.cli.machine"
    ),
    CliSeed(
        "lifecycle",
        "Report the recorded lifecycle state of a run.",
        module="lionhub.serve.cli.machine",
    ),
    _cli_seed("mcp", "Serve the lionagi MCP server (background job submit/query) over stdio."),
)


def _build_seed_by_token(seeds: tuple[CliSeed, ...]) -> dict[str, CliSeed]:
    by_token: dict[str, CliSeed] = {}
    for seed in seeds:
        for token in (seed.name, *seed.aliases):
            existing = by_token.get(token)
            if existing is not None:
                raise DuplicateRegistrationError(
                    f"Duplicate CLI seed token {token!r}: claimed by both "
                    f"{existing.name!r} and {seed.name!r}"
                )
            by_token[token] = seed
    return by_token


_cli_seeds: tuple[CliSeed, ...] = _CLI_SEEDS
_cli_seed_by_token: dict[str, CliSeed] = _build_seed_by_token(_cli_seeds)
_cli_realized: dict[str, Registration] = {}


def iter_cli_seeds() -> tuple[CliSeed, ...]:
    """Return the fixed CLI seed tuple in canonical order."""
    return _cli_seeds


def seed_for(command_name_or_alias: str) -> CliSeed | None:
    """Resolve a canonical command name or alias to its seed, or None if unknown."""
    return _cli_seed_by_token.get(command_name_or_alias)


def command_exists(command_name_or_alias: str) -> bool:
    """Report whether a token is a known canonical CLI command name or alias."""
    return command_name_or_alias in _cli_seed_by_token


def load_cli_command(seed: CliSeed) -> Registration:
    """Import a seed's module and compile its single matching CLI marker."""
    cached = _cli_realized.get(seed.name)
    if cached is not None:
        return cached
    from lionagi.ln import import_module

    module = import_module(seed.module)
    matches: list[tuple[Callable[..., Any], RegistrationMarker]] = []
    for obj in vars(module).values():
        marker = _read_registration_marker(obj)
        if marker is None or marker.cli is None or marker.cli.seed != seed.name:
            continue
        matches.append((obj, marker))
    if len(matches) != 1:
        raise RegistrationContractError(
            f"expected exactly one auto_register cli marker for seed {seed.name!r} "
            f"in {seed.module!r}, found {len(matches)}"
        )
    fn, marker = matches[0]
    if fn.__module__ != seed.module:
        raise RegistrationContractError(
            f"auto_register cli marker for seed {seed.name!r} is defined by "
            f"{fn.__module__!r}, not its seed module {seed.module!r}"
        )
    registration = Registration(
        order=_cli_seeds.index(seed),
        area=marker.area,
        module=fn.__module__,
        qualname=fn.__qualname__,
        handler=fn,
        http=None,
        cli=marker.cli,
    )
    _cli_realized[seed.name] = registration
    return registration


def _cli_version() -> str:
    from lionagi.version import __version__

    return __version__


def build_cli_parser(selected: CliSeed | None) -> CliBuild:
    """Build the root CLI parser, realizing only the selected seed's real parser."""
    from lionagi._deprecation import REMOVAL_RELEASE
    from lionagi._moved import HUB_STAYS

    parser = argparse.ArgumentParser(
        prog="li",
        description="lionagi command line — spawn subagents via any CLI-backed provider.",
        epilog=f"lionagi {REMOVAL_RELEASE} has no li command. {HUB_STAYS}",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {_cli_version()}",
        help="Print the installed lionagi version and exit.",
    )
    parser.add_argument(
        "--machine",
        action="store_true",
        help=(
            "Emit one machine-result JSON object on stdout and send every "
            "human-facing line to stderr."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    registration: Registration | None = None
    selected_parser: CliParserResult = None
    for seed in _cli_seeds:
        if selected is not None and seed.name == selected.name:
            registration = load_cli_command(seed)
            assert registration.cli is not None
            selected_parser = registration.cli.parser_factory(subparsers)
        else:
            subparsers.add_parser(seed.name, aliases=list(seed.aliases), help=seed.help)
    return CliBuild(
        parser=parser, seed=selected, registration=registration, selected_parser=selected_parser
    )
