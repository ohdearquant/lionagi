# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`li` — lionagi command line."""

from __future__ import annotations

import argparse
import io
import logging
import os
import signal
import sys
import traceback
from typing import get_args

from lionagi._feature_errors import MissingFeatureError
from lionagi.ln import import_module

try:
    from lionhub.serve.cli.catalog import build_cli_parser, seed_for
except ModuleNotFoundError as exc:
    _catalog_import_error: ModuleNotFoundError | None = exc
else:
    _catalog_import_error = None

if _catalog_import_error is None:
    from lionhub.state.log_channels import log_error, mask_credentials
else:
    # Without the hub its log channels are missing too, and the startup refusal still has to
    # reach stderr. The refusal message is built from a module name and fixed text, so there
    # is no credential in it to mask; the logger name matches the hub's error channel.

    def log_error(msg: str) -> None:
        logging.getLogger("lionagi.cli.error").error(msg)

    def mask_credentials(text: str) -> str:
        return text


# The canonical exit constant lives in the module whose absence this startup path reports.
_STARTUP_ENVIRONMENT_EXIT = 78
_job_import_error: ModuleNotFoundError | None = None
if _catalog_import_error is None:
    try:
        from lionhub.orchestration.job import (
            EXIT_CODE_ENVIRONMENT_ERROR,
            begin_invocation,
            end_invocation,
            run_was_allocated,
        )
    except ModuleNotFoundError as exc:
        _job_import_error = exc

# The errors that mean the installation lacks something the command needs: the union for
# annotations, the tuple for ``except`` clauses. The tuple is read from the union, so adding a
# type is one edit.
_EnvironmentFault = ModuleNotFoundError | MissingFeatureError
_ENVIRONMENT_FAULTS = get_args(_EnvironmentFault)


def _missing_requirement(exc: _EnvironmentFault) -> tuple[str, str]:
    """What the environment lacks, as the report names it, and the guidance that follows it.

    A ``ModuleNotFoundError`` names its module and carries no guidance. A
    ``MissingFeatureError`` is what the provider registry raises for a selected provider whose
    declared dependency, or whose bundled provider hub, is not installed: it names the missing
    import root when it has one and otherwise the distribution, and it carries the guidance for
    putting it right. That guidance is a short install command for a declared dependency and a
    whole sentence for the hub, so the report states it as a sentence of its own after the one
    that names what is missing, never inside it. The guidance is returned with its leading
    space, to be appended to the report as it stands, and is empty when there is none.
    """
    if isinstance(exc, MissingFeatureError):
        return exc.name or exc.missing_distribution, f" Guidance: {exc.install_hint}"
    return exc.name or "a required module", ""


def _load_orchestrate():
    return import_module(".orchestrate", package=__package__)


def _load_machine():
    return import_module(".machine", package=__package__)


def run_skill(argv: list[str]) -> int:
    return import_module(".skill", package=__package__).run_skill(argv)


def _print_playbook_help(name: str) -> int:
    """Print playbook-specific help: description, arguments, and usage."""
    from .orchestrate import _load_flow_spec, _resolve_playbook_path

    path, err = _resolve_playbook_path(name)
    if err is not None:
        log_error(err)
        return 1
    spec = _load_flow_spec(str(path))
    if not isinstance(spec, dict):
        log_error(f"failed to load playbook: {name}")
        return 1

    desc = spec.get("description", "").strip()
    args_schema = spec.get("args", {})
    hint = spec.get("argument-hint", "")

    print(f"Playbook: {name}")
    if desc:
        print(f"\n  {desc}\n")
    print(f"Usage: li play {name} {hint or '[args...] PROMPT'}")

    if isinstance(args_schema, dict) and args_schema:
        print("\nArguments:")
        for arg_name, field in args_schema.items():
            if not isinstance(field, dict):
                continue
            flag = f"--{arg_name.replace('_', '-')}"
            help_text = field.get("help", "")
            default = field.get("default")
            default_str = f" (default: {default})" if default not in (None, "") else ""
            print(f"  {flag:<24} {help_text}{default_str}")

    print(f'\nRun: li play {name} "<prompt>"')
    print(
        "\nCommon flags (forwarded to `li o flow`):\n"
        "  --bypass              Bypass all codex approvals/sandbox\n"
        "  --team-mode [NAME]    Create a fresh team for this flow\n"
        "  --timeout SECONDS     Hard wall-clock timeout\n"
        "  --save DIR            Save outputs to directory\n"
        "  --cwd DIR             Working directory for CLI endpoints\n"
        "  --effort LEVEL        Override effort level\n"
        "  --yolo                Auto-approve tool calls\n"
        "\n  Full list: li o flow --help"
    )
    return 0


# The unknown-subfield warning is shared with the runtime spec validator
# (warn_unknown_artifact_keys in lionagi/state/artifact_verifier.py).


def _handle_play_check(argv: list[str]) -> int:
    """`li play check <name>` — ADR-0064 D3 pre-flight artifact-contract validation; does not fire the playbook."""
    if not argv or argv[0].startswith("-"):
        print("Usage: li play check <name>")
        return 1
    name = argv[0]

    from lionhub.serve.cli.orchestrate import _load_flow_spec, _resolve_playbook_path
    from lionhub.state.artifact_verifier import (
        ArtifactPathError,
        resolve_artifact_contract,
        warn_unknown_artifact_keys,
    )

    path, err = _resolve_playbook_path(name)
    if err is not None:
        log_error(err)
        return 1
    spec = _load_flow_spec(str(path))
    if not isinstance(spec, dict):
        log_error(f"could not parse playbook spec at {path}")
        return 1

    artifacts_block = spec.get("artifacts")
    # Load the named agent profile so artifact_defaults join the merge; must
    # FAIL here (not green-light) when the real `li play` path would raise.
    agent_defaults = None
    agent_name = spec.get("agent")
    if agent_name:
        try:
            from lionhub.orchestration.spawn import load_agent_profile

            profile = load_agent_profile(agent_name)
            agent_defaults = getattr(profile, "artifact_defaults", None)
        except _ENVIRONMENT_FAULTS as exc:
            # The profile is fine; this installation cannot load it. Nothing has
            # run, so this is the environment, and returning the ordinary
            # failure code here would make it indistinguishable from a check
            # that found a genuinely broken playbook.
            missing, guidance = _missing_requirement(exc)
            log_error(
                f"playbook '{name}' references agent profile '{agent_name}', "
                f"which needs {missing}, and it is not installed in this "
                f"environment. Nothing was checked and no run was started. "
                f"Install the missing dependency, then re-run.{guidance}"
            )
            return EXIT_CODE_ENVIRONMENT_ERROR
        except Exception as exc:  # noqa: BLE001 — match runtime behaviour
            log_error(
                f"playbook '{name}' references agent profile "
                f"'{agent_name}' but it could not be loaded: {exc}. "
                f"Real `li play {name}` will fail at execution start; "
                f"fix the profile or remove the `agent:` field."
            )
            return 1

    if not artifacts_block and not agent_defaults:
        print(f"playbook '{name}': no `artifacts:` block declared (verification skipped).")
        return 0

    if artifacts_block:
        # Same warning the runtime validator emits via logger.warning;
        # printed here so it's visible on the pre-flight terminal.
        warn_unknown_artifact_keys(artifacts_block, source=f"playbook '{name}'")

    try:
        resolved = resolve_artifact_contract(
            playbook_artifacts=artifacts_block,
            agent_defaults=agent_defaults,
        )
    except ArtifactPathError as exc:
        log_error(f"playbook '{name}' artifact contract invalid: {exc}")
        return 1

    if resolved is None:
        print(f"playbook '{name}': empty contract (no expected artifacts).")
        return 0

    expected = resolved.get("expected", [])
    required = [e for e in expected if e.get("required", True)]
    optional = [e for e in expected if not e.get("required", True)]
    sources = [e.get("source") for e in expected]
    from_playbook = sum(1 for s in sources if s == "playbook")
    from_agent = sum(1 for s in sources if s == "agent_profile")
    print(f"playbook '{name}' artifact contract:")
    print(f"  expected: {len(expected)} ({len(required)} required, {len(optional)} optional)")
    if from_playbook or from_agent:
        print(f"  sources:  {from_playbook} from playbook, {from_agent} from agent_profile")
    for e in expected:
        flag = "REQUIRED" if e.get("required", True) else "OPTIONAL"
        src = e.get("source", "?")
        desc = e.get("description") or ""
        suffix = f" — {desc}" if desc else ""
        print(f"  [{flag}] {e['id']}  →  {e['path']}  (from {src}){suffix}")
    return 0


def _handle_play_shortcut(argv: list[str]) -> list[str] | int:
    """Expand `li play` sugar into `li o flow -p NAME ...`.

    Returns the rewritten argv (list[str]), or an exit code (int) if the
    subcommand fully handled the invocation (e.g. `li play list`).
    """
    if not argv or argv[0] != "play":
        return argv
    rest = argv[1:]
    if not rest:
        print("Usage: li play <name> [args...]  |  li play list")
        return 1
    head = rest[0]
    if head == "list":
        from .orchestrate import list_playbooks

        names = list_playbooks()
        if not names:
            print("(no playbooks found)")
            return 0
        for name in names:
            print(name)
        return 0
    if head == "check":
        return _handle_play_check(rest[1:])
    if head == "status":
        from .status import run_play_status

        return run_play_status(rest[1:])
    if head == "--resume":
        return ["o", "flow", *rest]

    if not head.startswith("-"):
        # NAME comes first — fast path. Custom playbook args (from the
        # playbook's own `args:` schema) are only recognized once they
        # follow NAME, so this path leaves them untouched.
        name, other = head, rest[1:]
    else:
        # A flag precedes NAME; probe with the flow subparser's base flags
        # only (playbook-specific args aren't injected yet) just to locate
        # NAME — see docs/internals/cli.md. Custom flags before NAME aren't
        # supported; they must follow it.
        probe_parser = argparse.ArgumentParser(prog="li", add_help=False)
        probe_sub = probe_parser.add_subparsers(dest="command")
        fl_probe = _load_orchestrate().add_orchestrate_subparser(probe_sub)["flow"]
        if "--" in rest:
            i = rest.index("--")
            p_head, p_post = rest[:i], rest[i + 1 :]
        else:
            p_head, p_post = rest, []
        # Strip help tokens from the probe input only (argparse would print
        # flow help and exit); the reconstruction below still sees them.
        p_head_probe = [t for t in p_head if t not in ("--help", "-h")]
        p_ns, p_extras = fl_probe.parse_known_args(p_head_probe)
        unknown = [e for e in p_extras if e.startswith("-") and e != "-"]
        if unknown:
            log_error(f"unrecognized arguments: {' '.join(unknown)}")
            return 1
        bare = [*(p_ns.query or []), *p_extras, *p_post]
        if not bare:
            log_error(
                "playbook NAME is required\n"
                'Usage: li play <name> "<prompt>" [--bypass --team-mode TEAM --timeout N ...]\n'
                "Flags may appear anywhere relative to NAME and the prompt."
            )
            return 1
        name = bare[0]
        # Remove NAME from the partition it was selected from, never by
        # string value across argv (an earlier flag VALUE equal to NAME
        # must not be deleted in its place).
        if p_ns.query or p_extras:
            head_tokens = list(p_head)
            head_tokens.remove(name)
            other = head_tokens + (["--", *p_post] if p_post else [])
        else:
            other = [*p_head, "--", *p_post[1:]]

    if "--help" in other or "-h" in other:
        return _print_playbook_help(name)
    # Rewrite `play [...] <name> [...]` → `o flow -p <name> [...]`
    return ["o", "flow", "-p", name, *other]


def _parse_prompt_args(parser: argparse.ArgumentParser, tail: list[str]) -> argparse.Namespace:
    """Parse *tail* with flags anywhere around the [MODEL] PROMPT positionals.

    Words after a ``--`` sentinel never reach the parser, so prompt text such as
    ``--bypass`` cannot toggle a flag; words the parser leaves over join ``query``
    in order, and a leftover word that looks like a flag is an error.
    """
    if "--" in tail:
        i = tail.index("--")
        head, post = tail[:i], tail[i + 1 :]
    else:
        head, post = tail, []
    args, extras = parser.parse_known_args(head)
    unknown = [e for e in extras if e.startswith("-") and e != "-"]
    if unknown:
        parser.error(f"unrecognized arguments: {' '.join(unknown)}")
    args.query = [*(args.query or []), *extras, *post]
    return args


def _args_before_sentinel(argv: list[str]) -> list[str]:
    try:
        return argv[: argv.index("--")]
    except ValueError:
        return argv


def _run(argv: list[str] | None = None) -> int:
    if _catalog_import_error is not None:
        raise _catalog_import_error

    # Defer setup so missing dependencies reach the environment-fault wrapper,
    # while any saved catalog fault takes precedence.
    from lionhub.orchestration.console import configure_cli_logging

    # Resolve verbose before any CLI code emits (argparse hasn't run yet).
    _argv = argv if argv is not None else sys.argv[1:]
    # Scan only before the '--' sentinel so a scheduled action_prompt
    # containing '--verbose' can't flip verbose mode.
    _pre_sentinel = _args_before_sentinel(_argv)
    verbose = "-v" in _pre_sentinel or "--verbose" in _pre_sentinel
    configure_cli_logging(verbose)

    # Machine mode is answered before any other path can write to stdout, and
    # never inferred from the terminal shape. The dispatcher owns stdout from
    # here and emits one JSON object; everything human-facing goes to stderr.
    if "--machine" in _pre_sentinel:
        machine = _load_machine()
        return machine.dispatch_machine(machine.strip_machine_flag(_argv))

    # `li ... | head` should stop quietly rather than print a BrokenPipeError
    # traceback. The machine path above keeps the interpreter's default SIGPIPE
    # disposition instead, since not every write there belongs to the command
    # (e.g. a DB driver's worker thread signalling a closing event loop).
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)

    # Same pre-argparse scan, so a project-scoped .lionagi/settings.yaml
    # next to a `--cwd DIR` target isn't missed in favor of the shell's cwd.
    # Scans every token (never breaks early) so a repeated `--cwd` mirrors
    # argparse's own last-one-wins precedence instead of taking the first.
    _cwd_override: str | None = None
    for _i, _tok in enumerate(_pre_sentinel):
        if _tok == "--cwd" and _i + 1 < len(_pre_sentinel):
            _cwd_override = _pre_sentinel[_i + 1]
        elif _tok.startswith("--cwd="):
            _cwd_override = _tok.split("=", 1)[1]

    # The first of the two settings-driven notify bootstrap points (Studio
    # service startup is the other); resolution failures are swallowed inside.
    from lionhub.state.lifecycle.notify_settings import register_settings_terminal_callback

    register_settings_terminal_callback(project_dir=_cwd_override)

    # `li skill NAME` dispatches directly, never falling through to argparse.
    if _argv and _argv[0] == "skill":
        return run_skill(_argv[1:])

    # `li play NAME [...]` is sugar for `li o flow -p NAME [...]`; rewrite
    # argv before argparse runs (also handles `li play list`).
    rewritten = _handle_play_shortcut(_argv)
    if isinstance(rewritten, int):
        return rewritten
    _argv = rewritten

    # `li agent status` is a pure-read surface, not a prompt to send — must
    # be intercepted before intermixed agent-flag parsing below.
    if _argv and _argv[0] == "agent" and len(_argv) > 1 and _argv[1] == "status":
        from .status import run_agent_status

        return run_agent_status(_argv[2:])

    # `li monitor run <id>` is a wait-for-terminal primitive; intercepted so
    # argparse's positional `id` slot doesn't swallow "run" as an entity-id.
    if _argv and _argv[0] in ("monitor", "mon") and len(_argv) > 1 and _argv[1] == "run":
        from .monitor import run_monitor_wait

        return run_monitor_wait(_argv[2:])

    # `li wait <id> [<id2> ...]` — ADR-0035 completion contract; intercepted
    # for the same reason as `monitor run` above.
    if _argv and _argv[0] == "wait":
        from .wait import run_wait

        return run_wait(_argv[1:])

    selected = seed_for(_argv[0]) if _argv else None
    try:
        build = build_cli_parser(selected)
    except _ENVIRONMENT_FAULTS as exc:
        # An environment fault, not a command-scoped one — nothing ran, so
        # exit 78 rather than the 1 a started-and-failed run would return.
        missing, guidance = _missing_requirement(exc)
        log_error(
            f"command {_argv[0]!r} cannot run: {missing} is not installed in this "
            "environment. No run was started, so this is an unusable environment "
            f"rather than a failed run. Install the missing dependency, then re-run.{guidance}"
        )
        return EXIT_CODE_ENVIRONMENT_ERROR
    except Exception as exc:
        # Any other lazy command module that fails to import surfaces here at
        # dispatch; report it as a command-scoped error, not a traceback.
        log_error(f"command {_argv[0]!r} failed to load: {type(exc).__name__}: {exc}")
        return 1
    parser, selected_parser = build.parser, build.selected_parser

    # `li o flow -p NAME`: inject the playbook's declared args as flags on
    # the flow sub-parser before argparse runs, so prompts don't swallow them.
    orch_parsers: dict[str, argparse.ArgumentParser] | None = None
    if selected is not None and selected.name == "orchestrate":
        orch_parsers = selected_parser
        try:
            _argv = _load_orchestrate()._prepare_playbook(orch_parsers["flow"], _argv)
        except ValueError as exc:
            log_error(str(exc))
            return 1

    # `li agent` parses standalone so flags may appear anywhere relative to
    # [MODEL] PROMPT. parse_intermixed_args is unusable: it drops the `--`
    # sentinel between passes, letting a prompt like "--bypass" after `--`
    # toggle real flags on re-parse. Split at the sentinel ourselves instead.
    if selected is not None and selected.name == "agent":
        args = _parse_prompt_args(selected_parser, _argv[1:])
        return build.registration.handler(args)

    # `li o flow` / `li o fanout` parse standalone for the same reason as
    # `agent` above (nested subparser dispatch can't intermix flags with
    # the [MODEL] PROMPT positionals). See docs/internals/cli.md.
    if (
        _argv
        and selected is not None
        and selected.name == "orchestrate"
        and len(_argv) > 1
        and _argv[1] in ("fanout", "flow")
    ):
        sub_name = _argv[1]
        assert orch_parsers is not None
        tail = _argv[2:]
        forwarded = None
        if sub_name == "flow":
            from lionhub.orchestration.flow.spec import _take_playbook_args

            try:
                forwarded = _take_playbook_args(tail)
            except ValueError as exc:
                log_error(str(exc))
                return 1
        args = _parse_prompt_args(orch_parsers[sub_name], tail)
        if forwarded is not None:
            vars(args)["playbook.args"] = forwarded
        args.command = "orchestrate"
        args.orch_command = sub_name
        return build.registration.handler(args)

    # `li schedule ...` parses its own subparser directly (mirroring the
    # `agent` special-case above) so an unrecognized flag gets a one-line
    # "did you mean --X?" suggestion instead of argparse's generic usage dump.
    if selected is not None and selected.name == "schedule":
        schedule_parser = selected_parser
        from lionhub.orchestration.schedule.parsing import QUICK_CREATE_KINDS

        # `li schedule create <kind> <name> ...` — a typed quick-create form
        # additive to the legacy flat `li schedule create NAME ...`. The kind
        # token is reserved (agent/flow/playbook/command) and dispatched here,
        # before argparse ever sees it, so the legacy positional NAME keeps
        # working unchanged for any other value.
        if len(_argv) > 2 and _argv[1] == "create" and _argv[2] in QUICK_CREATE_KINDS:
            from lionhub.serve.cli.schedule import run_schedule_quick_create

            return run_schedule_quick_create(_argv[2], _argv[3:])
        ns, extras = schedule_parser.parse_known_args(_argv[1:])
        if extras:
            from lionhub.orchestration.schedule.parsing import suggest_schedule_flag

            # Did-you-mean only applies to dash-prefixed tokens; a bare
            # positional has no "real flag" to guess.
            for tok in extras:
                if tok.startswith("-") and tok != "-":
                    suggestion = suggest_schedule_flag(tok)
                    if suggestion:
                        log_error(f"unrecognized argument {tok!r} — did you mean {suggestion!r}?")
                        continue
                log_error(f"unrecognized argument: {tok}")
            return 2
        return build.registration.handler(ns)

    args = parser.parse_args(_argv)

    if selected is not None:
        assert build.registration is not None
        return build.registration.handler(args)

    parser.print_help()
    return 1


def _report_broken_environment(exc: _EnvironmentFault, *, exit_code: int, argv: list[str]) -> int:
    """Report a missing import as an environment fault, not a failed run.

    A ``ModuleNotFoundError`` reaching the top of the CLI means some import
    failed and nothing along the way handled it, and so does the
    ``MissingFeatureError`` the provider registry raises for a selected provider
    whose declared dependency is not installed. Reporting it the way a failed
    run is reported tells every caller the wrong thing: the command looks like
    it executed and came back empty. That is how a dependency dropping out of an
    environment reads downstream as a crashed agent.

    Only called once it is established that no run was allocated, which is what
    makes the message's claim true rather than merely likely. See ``main``.

    The traceback is printed first because it names the import chain and is the
    only thing that identifies which package went missing and from where. The
    single-line summary goes last so that a caller which keeps only the tail of
    stderr still receives the diagnosis rather than the middle of a stack.
    Machine mode also attempts an unavailable envelope on stdout. A failure
    preparing or writing that envelope leaves the environment exit code intact.
    """
    if sys.stderr is not None:
        # With stderr closed, print_exc() falls back to stdout, which would put
        # the traceback where only the envelope may go.
        traceback.print_exc()
    missing, guidance = _missing_requirement(exc)
    message = (
        f"cannot start: {missing} is not installed in this environment. "
        "No run was started, so this is an unusable environment rather than a "
        f"failed run. Install the missing dependency, then re-run.{guidance}"
    )
    log_error(message)
    if "--machine" in _args_before_sentinel(argv):
        from ._machine_envelope import _encode_envelope, _failure

        try:
            envelope = _failure("unavailable", mask_credentials(message), {"exit_code": exit_code})
            encoded = _encode_envelope(envelope)
            stdout = sys.stdout
            if stdout is None:
                # Started with stdout closed: there is nowhere to write the envelope.
                return exit_code
            try:
                fd = stdout.fileno()
            except (AttributeError, io.UnsupportedOperation):
                stream = getattr(stdout, "buffer", None)
                if stream is None:
                    stdout.write(encoded)
                    stdout.flush()
                else:
                    stream.write(encoded.encode("utf-8"))
                    stream.flush()
            else:
                # A failed buffered flush can retry at interpreter shutdown
                # and replace the intended exit status.
                remaining = memoryview(encoded.encode("utf-8"))
                while remaining:
                    written = os.write(fd, remaining)
                    if not written:
                        break
                    remaining = remaining[written:]
        except (OSError, ValueError):
            pass
    return exit_code


def _caused_by(exc: BaseException, kind: type[BaseException]) -> bool:
    """Whether *exc*, or an exception it was raised from, is a *kind*.

    Follows ``__cause__`` only: an exception raised ``from`` another one carries it on
    purpose, as a worker build failure carries the refusal that stopped the build.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, kind):
            return True
        seen.add(id(current))
        current = current.__cause__
    return False


def main(argv: list[str] | None = None) -> int:
    """Entry point for the ``li`` console script.

    Wraps the real implementation so that a missing dependency is reported as a
    broken environment rather than as a failed run, but only where that is
    actually true. A lazily imported module can go missing after a command has
    already allocated a run, and there a run id, a run directory and a manifest
    exist on disk; calling that an unusable environment would tell the caller
    nothing was executed while durable state sits in the runs directory. So the
    allocation marker decides, and once a run exists the error is left to
    propagate and be reported the way any other failure during a run is.
    """
    argv = argv if argv is not None else sys.argv[1:]
    if list(argv[:2]) == ["hooks", "run"]:
        # A harness's hook command answers by its own exit contract (ADR-0048 Amendment 3
        # P5): exit 2 is a refusal there, so no startup fault or argparse exit may reach it.
        # Imported here so the entry module keeps its startup import boundary.
        try:
            from lionhub.hooks.dispatch import run_hooks_dispatch
        except ModuleNotFoundError as exc:
            if sys.stderr is not None:
                print(f"li hooks run: cannot answer: {exc}", file=sys.stderr)
            return 1
        return run_hooks_dispatch(argv[2:])
    startup_error = (
        _catalog_import_error if _catalog_import_error is not None else _job_import_error
    )
    if startup_error is not None:
        try:
            raise startup_error
        except _ENVIRONMENT_FAULTS as exc:
            return _report_broken_environment(exc, exit_code=_STARTUP_ENVIRONMENT_EXIT, argv=argv)
    begin_invocation()
    try:
        return _run(argv)
    except _ENVIRONMENT_FAULTS as exc:
        if run_was_allocated():
            raise
        return _report_broken_environment(exc, exit_code=EXIT_CODE_ENVIRONMENT_ERROR, argv=argv)
    except Exception as exc:
        # A gated run's refusal of an untrusted project .lionagi directory (ADR-0088
        # Amendment 2) is its answer, printed whole, also when it arrives as the cause of
        # a flow or fanout worker's build failure, whose text names the worker; anything
        # else propagates unchanged. Looked up in sys.modules so startup imports nothing
        # new for it.
        trust = sys.modules.get("lionagi._lionagi_dir_trust")
        if trust is None or not _caused_by(exc, trust.UntrustedLionagiDirError):
            raise
        log_error(str(exc))
        return 1
    finally:
        end_invocation()


if __name__ == "__main__":
    sys.exit(main())
