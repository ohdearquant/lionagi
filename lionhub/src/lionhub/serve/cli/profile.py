# SPDX-License-Identifier: Apache-2.0
"""Inspect an agent profile and optionally check its CLI model on the run's account."""

from __future__ import annotations

import argparse
from typing import Any

from lionhub.serve.cli.registration import CliDeclaration, auto_register


def _show_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("name", help="Agent profile name.")
    parser.add_argument(
        "--check-availability",
        action="store_true",
        help=(
            "Ask the signed-in CLI (codex or Antigravity) whether the account the profile runs "
            "on lists the resolved model. A codex model is checked as for a run with no "
            "forwarded MCP servers."
        ),
    )


def _add_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser("profile", help="Inspect agent profiles.")
    commands = parser.add_subparsers(dest="profile_command", required=True)
    _show_arguments(commands.add_parser("show", help="Show a profile and its resolved model."))
    return parser


def _show(args: argparse.Namespace) -> dict[str, Any]:
    from lionhub.serve.mcp.roster import profile_show

    result = profile_show(args.name)
    if args.check_availability:
        model = result.get("cli_model")
        codex = _codex_cli_model(result["resolved"])
        if codex is not None:
            result["cli_model"] = codex
        elif model is None:
            result["cli_model"] = _unlisted_cli_model(result["resolved"])
        else:
            from lionagi.ln.concurrency import run_async
            from lionhub.providers.google.gemini_code import _probe_agy_model

            answer = run_async(_probe_agy_model(model["name"], result["resolved"]))
            model.update(availability=answer.availability, reason=answer.reason)
    return result


def _unlisted_cli_model(resolved: dict[str, Any]) -> dict[str, Any]:
    """The check for a profile whose model is neither codex nor Antigravity.

    A Claude Code model is ``unknown`` with the reason ``li agent`` gives before such a run: the
    CLI has no command that lists an account's models. Any other model runs on no CLI account,
    so no check applies, and the answer says so (``not_applicable``) rather than reading like
    a check that ran and failed.
    """
    model = resolved.get("model")
    if isinstance(model, str) and model:
        from lionagi.ln.concurrency import run_async
        from lionhub.providers.model_availability import check_model_availability
        from lionhub.providers.model_spec import BACKENDS, parse_model_spec

        provider, separator, _ = BACKENDS.get(model, model).partition("/")
        if separator:
            _, _, name = parse_model_spec(model).model.partition("/")
            answer = run_async(check_model_availability(provider, name))
            if answer is not None:
                return {
                    "name": answer.model,
                    "availability": answer.availability,
                    "reason": answer.reason,
                }
    return {
        "name": None,
        "availability": "not_applicable",
        "reason": "the profile's model does not run on a CLI with a signed-in account to ask",
    }


def _codex_cli_model(resolved: dict[str, Any]) -> dict[str, Any] | None:
    """The availability check ``li agent`` makes before a new codex run, for a codex profile.

    Asked of the codex home the run would use: the one the profile's ``account`` or
    ``codex_home`` names, else this process's own. A model that names a codex config profile is
    checked as the model that profile resolves to, with its settings laid over the home config,
    as the run would send it (ADR-0041 Amendment 13 D5). None for a profile whose model is not
    codex. An account the run would refuse is refused here too; a config profile that cannot be
    read is ``unknown`` with the reason, while a run of that model fails before it starts.

    The check is the one for a run with no forwarded MCP servers. A run's server set comes from
    how it is launched (``--mcp-config``, ``--no-mcp-config``, the profile's ``mcp`` and a
    ``.mcp.json`` found from where it starts), none of which a profile shows, and a server that
    carries ``env`` or ``http_headers`` makes the run select a codex profile of its own in place
    of the home config's root ``profile`` key.
    """
    model = resolved.get("model")
    if not isinstance(model, str) or not model:
        return None
    from lionagi.service.connections.registry import EndpointRegistry
    from lionhub.providers.model_spec import BACKENDS, parse_model_spec

    provider, separator, _ = BACKENDS.get(model, model).partition("/")
    if not separator or EndpointRegistry.canonical_provider(provider) != "codex":
        return None
    _, _, name = parse_model_spec(model).model.partition("/")

    from lionagi.ln.concurrency import run_async
    from lionhub.agent.subscription_accounts import resolve_leg_account
    from lionhub.providers.model_availability import (
        _codex_check_request,
        check_model_availability,
    )
    from lionhub.providers.openai._codex_profile import resolve_codex_config_profile

    leg_account = resolve_leg_account(
        provider, account=resolved.get("account"), codex_home=resolved.get("codex_home")
    )
    env = leg_account.env if leg_account is not None else None
    try:
        config_profile = resolve_codex_config_profile(name, env)
    except ValueError as exc:
        return {
            "name": name,
            "availability": "unknown",
            "reason": f"the codex config profile could not be read ({exc})",
        }
    overrides: dict[str, Any] = {}
    if config_profile is not None:
        name, overrides = config_profile
    answer = run_async(
        check_model_availability(
            provider,
            name,
            env=env,
            codex_request=_codex_check_request({"config_overrides": overrides}),
        )
    )
    return {"name": answer.model, "availability": answer.availability, "reason": answer.reason}


@auto_register(area="profile", cli=CliDeclaration(seed="profile", parser_factory=_add_parser))
def _run(args: argparse.Namespace) -> int:
    from lionhub.orchestration.console import log_error

    try:
        result = _show(args)
    except (FileNotFoundError, ValueError) as exc:
        log_error(str(exc))
        return 1
    print(f"Profile: {result['name']}")
    print(f"Configured model: {result['resolved']['model']}")
    if model := result.get("cli_model"):
        print(f"CLI model: {model['name'] or 'none'}")
        print(f"Account availability: {model['availability']}")
        if model.get("reason"):
            print(f"Reason: {model['reason']}")
    return 0


def _machine_show(argv: list[str]) -> dict[str, Any]:
    from .machine import MachineError, machine_parser, parse_machine_argv

    parser = machine_parser("li profile show")
    _show_arguments(parser)
    args = parse_machine_argv(parser, argv)
    try:
        return _show(args)
    except FileNotFoundError as exc:
        raise MachineError("not_found", str(exc)) from exc
    except ValueError as exc:
        raise MachineError("invalid_input", str(exc)) from exc


def machine_result(argv: list[str]) -> dict[str, Any]:
    from .machine import machine_subcommand

    return machine_subcommand("profile", argv, {"show": _machine_show}, without_seam={})
