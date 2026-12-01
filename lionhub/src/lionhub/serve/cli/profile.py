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
        help="Ask the signed-in Antigravity CLI whether its account lists the resolved model.",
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
        if model is None:
            result["cli_model"] = {"name": None, "availability": "unknown"}
        else:
            from lionagi.ln.concurrency import run_async
            from lionhub.providers.google.gemini_code import _probe_agy_model

            model["availability"] = run_async(_probe_agy_model(model["name"], result["resolved"]))
    return result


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
        print(f"CLI model: {model['name'] or 'unknown'}")
        print(f"Account availability: {model['availability']}")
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
