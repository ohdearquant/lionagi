# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`li orchestrate` — multi-agent orchestration patterns (fanout, flow)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from lionagi._errors import TimeoutError as LionTimeoutError
from lionagi._provider_errors import NestedAgentRefusedError
from lionagi.libs.path_safety import validate_path_component as validate_path_component
from lionagi.ln.concurrency import is_cancelled, run_async
from lionhub.orchestration.console import hint, log_error
from lionhub.orchestration.flow.checkpoint import FlowResumeError
from lionhub.orchestration.flow.parsing import _add_mcp_config_args as _add_mcp_config_args
from lionhub.orchestration.flow.parsing import (
    add_orchestrate_subparser as add_orchestrate_subparser,
)
from lionhub.orchestration.flow.spec import (
    FLOW_SPEC_FIELDS,
    load_flow_spec,
    validate_flow_args_schema,
    validate_flow_spec_fields,
)
from lionhub.orchestration.job import EXIT_CODE_BY_STATUS
from lionhub.orchestration.spec_limits import MAX_SPEC_PROMPT_CHARS
from lionhub.providers._subagent_admission import refuse_nested_agent
from lionhub.serve.cli.registration import CliDeclaration, auto_register

from .fanout import FanoutPlanError, _run_fanout
from .flow import FlowPlanError, _resume_flow, _run_flow, _validate_flow_invocation

# ── flow-spec helpers ────────────────────────────────────────────────────────

_FLOW_SPEC_FIELDS = FLOW_SPEC_FIELDS
_validate_args_schema = validate_flow_args_schema
_validate_spec_fields = validate_flow_spec_fields


def _scan_argv_for_playbook_name(argv: list[str]) -> str | None:
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            break
        if tok in ("-p", "--playbook"):
            if i + 1 < len(argv):
                return argv[i + 1]
            return None
        if tok.startswith("--playbook="):
            return tok.split("=", 1)[1]
        i += 1
    return None


def _derive_args_schema_from_spec(spec: dict) -> dict:
    if isinstance(spec.get("args"), dict):
        schema: dict = {}
        for name, field in spec["args"].items():
            if not isinstance(field, dict):
                continue
            schema[name] = {
                "type": field.get("type", "str"),
                "default": field.get("default"),
                "help": field.get("help", ""),
            }
        return schema
    if spec.get("argument-hint"):
        return _parse_argument_hint(spec["argument-hint"])
    return {}


def _prepare_playbook(flow_parser: argparse.ArgumentParser, argv: list[str]) -> list[str]:
    """Project flags and run from the same approved playbook when a version is supplied."""
    import re

    version = None
    for i, arg in enumerate(argv):
        if arg == "--":
            break
        option, _, raw = arg.partition("=")
        if option != "--playbook.version":
            continue
        if version is not None or not re.fullmatch(r"sha256:[0-9a-f]{64}", raw):
            raise ValueError("Invalid playbook version")
        version, index = raw, i
    if version is None:
        inject_playbook_schema_into_parser(flow_parser, argv)
        return argv

    qualified_name = _scan_argv_for_playbook_name(argv) or ""
    if argv[1:2] != ["flow"] or not re.fullmatch(
        r"global/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", qualified_name
    ):
        raise ValueError("Expected an approved playbook name")
    from lionagi._paths import checked_lionagi_home
    from lionhub.orchestration.flow.spec import _ApprovedPlaybook, _read_flow_spec

    name = qualified_name.partition("/")[2]
    try:
        if qualified_name in _plugin_playbook_files():
            raise ValueError
        root = checked_lionagi_home("Operator playbooks") / "playbooks"
        path, error = _resolve_global_playbook_path(name, root=root)
        if error is not None or path is None:
            raise ValueError
        spec = _read_flow_spec(path, version)
        if "args" in spec and _validate_args_schema(spec["args"]) is not None:
            raise ValueError
    except Exception:
        raise ValueError(f"Cannot verify approved playbook {name!r}") from None
    _inject_playbook_flags(flow_parser, spec)
    flow_parser.set_defaults(**{"playbook.approved": _ApprovedPlaybook(qualified_name, path, spec)})
    return argv[:index] + argv[index + 1 :]


def inject_playbook_schema_into_parser(
    flow_parser: argparse.ArgumentParser, argv: list[str]
) -> dict:
    """Pre-scan argv for playbook; inject declared args as parser flags."""
    name = _scan_argv_for_playbook_name(argv)
    if not name:
        return {}
    path, err = _resolve_playbook_path(name)
    if err is not None:
        return {}  # Defer error reporting to run_orchestrate
    spec = _load_flow_spec(str(path))
    if not isinstance(spec, dict):
        return {}
    return _inject_playbook_flags(flow_parser, spec)


def _inject_playbook_flags(flow_parser: argparse.ArgumentParser, spec: dict) -> dict:
    schema = _derive_args_schema_from_spec(spec)
    if not schema:
        return {}
    reserved: set[str] = set()
    for action in flow_parser._actions:
        for opt in getattr(action, "option_strings", ()):
            reserved.add(opt)
    resolved_schema: dict = {}
    for arg_name, field in schema.items():
        cli_flag = "--" + arg_name.replace("_", "-")
        if cli_flag in reserved:
            import logging as _logging

            _logging.getLogger("lionagi.cli").warning(
                "playbook arg %r (%s) collides with built-in flag; "
                "rename it in the playbook to use it",
                arg_name,
                cli_flag,
            )
            continue
        type_str = field.get("type", "str")
        # A playbook that declares no help for its own argument still gets a line worth
        # reading, rather than a blank column in `--help`.
        help_text = field.get("help") or (
            f"Playbook argument {arg_name!r} ({type_str}), declared by this playbook's args: block."
        )
        if type_str == "bool":
            flow_parser.add_argument(
                cli_flag,
                dest=arg_name,
                action="store_true",
                default=None,
                help=help_text,
            )
        else:
            flow_parser.add_argument(
                cli_flag,
                dest=arg_name,
                default=None,
                help=help_text,
                metavar=type_str.upper(),
            )
        resolved_schema[arg_name] = field
    flow_parser.set_defaults(_playbook_args_schema=resolved_schema)
    return resolved_schema


def _plugin_playbook_files() -> dict[str, tuple[str, Path]]:
    """``<plugin>/<name>`` -> (plugin name, playbook path) for every ACTIVE
    plugin (trusted+enabled+compatible).

    A plugin's playbooks only ever join the search *after* project and
    global playbooks: local files always win, and an untrusted or disabled
    plugin contributes nothing here at all.
    """
    from lionagi.plugins import PluginRegistry

    return PluginRegistry.active_playbook_files()


def _resolve_plugin_playbook_path(name: str) -> Path | None:
    from lionhub.orchestration._plugin_files import _resolve_plugin_file

    return _resolve_plugin_file(name, _plugin_playbook_files())


def _warn_if_shadowing_plugin_playbook(name: str) -> None:
    from lionhub.orchestration._plugin_files import _warn_if_shadowing_plugin_file

    _warn_if_shadowing_plugin_file(name, _plugin_playbook_files(), "playbook")


#: The token prefix that names a playbook in the user's own ``~/.lionagi/playbooks/``.
_GLOBAL_PLAYBOOK_PREFIX = "global"


def _global_playbook_file(name: str) -> Path:
    """Where the user's own playbook NAME lives: ``~/.lionagi/playbooks/NAME.playbook.yaml``."""
    return Path.home() / ".lionagi" / "playbooks" / f"{name}.playbook.yaml"


def _warn_if_shadowing_global_playbook(name: str, matched_dir: Path) -> None:
    """Log a shadow warning when a project-local playbook hides the same-named global one.

    The nearer (project-local) file always wins on a bare-name collision;
    this only makes the shadowing visible instead of silent — an untrusted
    checkout could otherwise supply model instructions the user did not
    intend to run whenever they invoke a familiar (globally-defined) name.
    The warning names the ``global/NAME`` spelling that runs the global file.
    """
    global_dir = Path.home() / ".lionagi"
    if matched_dir == global_dir:
        return
    global_candidate = _global_playbook_file(name)
    if not global_candidate.is_file():
        return

    from lionhub.orchestration.console import warn

    local_candidate = matched_dir / "playbooks" / f"{name}.playbook.yaml"
    warn(
        f"playbook {name!r} at {local_candidate} shadows the global playbook "
        f"at {global_candidate}; using the project-local file (run the global one "
        f"with '{_GLOBAL_PLAYBOOK_PREFIX}/{name}')."
    )


def _playbook_resolution(name: str, path: object) -> dict[str, str]:
    """What a run records about how the playbook it was given resolved.

    ``playbook_path`` is the file that runs. ``playbook_shadowed`` is the user's own global
    playbook of the same name, present when a bare NAME resolved to another file while that
    global file exists: a bare name reaches the global file before any plugin, so the file
    it resolved to is a project-local one that hid it.
    """
    resolution = {"playbook_path": str(path)}
    if "/" in name:
        return resolution
    global_file = _global_playbook_file(name)
    try:
        hidden = global_file.is_file() and not global_file.samefile(path)
    except OSError:
        hidden = False
    if hidden:
        resolution["playbook_shadowed"] = str(global_file)
    return resolution


def _resolve_global_playbook_path(
    name: str, *, root: Path | None = None
) -> tuple[Path | None, str | None]:
    """Resolve ``global/NAME`` within the selected playbooks directory."""
    candidate = _global_playbook_file(name) if root is None else root / f"{name}.playbook.yaml"
    if not candidate.is_file():
        return (
            None,
            f"playbook not found: no {name!r} in {candidate.parent} "
            f"(named as '{_GLOBAL_PLAYBOOK_PREFIX}/{name}')",
        )
    try:
        candidate.resolve(strict=True).relative_to(candidate.parent.resolve(strict=True))
    except (OSError, ValueError):
        return (
            None,
            f"playbook {name!r} resolves outside playbooks root (symlink escape blocked)",
        )
    from lionagi._lionagi_dir_trust import check_lionagi_dir

    check_lionagi_dir("playbook", candidate, candidate.parent.parent)
    return candidate, None


def list_playbooks() -> list[str]:
    """List available playbook names, merged across ``.lionagi/`` dirs and active plugins.

    Plugin-declared playbooks are namespaced as ``<plugin>/<name>``.
    """
    from lionagi._paths import find_lionagi_dirs

    seen: set[str] = set()
    for d in find_lionagi_dirs():
        playbooks_dir = d / "playbooks"
        if not playbooks_dir.is_dir():
            continue
        for p in sorted(playbooks_dir.glob("*.playbook.yaml")):
            if p.is_file():
                seen.add(p.name.removesuffix(".playbook.yaml"))
    seen.update(_plugin_playbook_files().keys())
    return sorted(seen)


def _resolve_playbook_path(name: str) -> tuple[object, str | None]:
    """Resolve a playbook NAME to (Path, None) or (None, error_message).

    Searches project-local then global ``.lionagi/playbooks/`` (via
    ``find_lionagi_dirs()``), then active plugin bundles: a plugin's
    playbooks join the search only after a project/global miss (bare name),
    or via an explicit ``<plugin>/<name>`` token, and only for a plugin that
    is trusted + enabled + version-compatible (see ``lionagi.plugins``).

    ``global/<name>`` names the user's own ``~/.lionagi/playbooks/<name>.playbook.yaml``,
    so a project-local file of the same name cannot hide it. An active plugin named
    ``global`` that declares ``<name>`` keeps that token, as it did before the spelling
    existed; a warning then says the global file was not used.

    In a gated run, a project playbook from an untrusted ``.lionagi`` directory raises
    ``UntrustedLionagiDirError`` (``lionagi._lionagi_dir_trust``) instead of returning.
    """
    from lionagi._paths import find_lionagi_dirs
    from lionagi.libs.path_safety import validate_path_component

    if not name or not isinstance(name, str):
        return None, "playbook name must be a non-empty string"

    plugin_token = "/" in name
    if plugin_token:
        # A `<plugin>/<name>` token is opaque to the single-component
        # validator (which forbids '/'); validate each half separately
        # instead of rejecting the whole string outright — this is exactly
        # the shape ADR-0088 D6 specifies for a plugin-namespaced playbook.
        plugin_part, _, playbook_part = name.partition("/")
        try:
            validate_path_component(plugin_part, label="plugin NAME")
            validate_path_component(playbook_part, label="playbook NAME")
        except ValueError:
            return (
                None,
                "playbook NAME must be a bare identifier or <plugin>/<name> "
                f"token, got {name!r}. Use -f /abs/path.yaml for ad-hoc specs.",
            )
    else:
        try:
            validate_path_component(name, label="playbook NAME")
        except ValueError:
            return (
                None,
                f"playbook NAME must be a bare identifier, got {name!r}. "
                "Use -f /abs/path.yaml for ad-hoc specs.",
            )
        plugin_part = playbook_part = None

    dirs = find_lionagi_dirs()

    if not plugin_token:
        for d in dirs:
            playbooks_dir = d / "playbooks"
            candidate = playbooks_dir / f"{name}.playbook.yaml"
            if not candidate.is_file():
                continue
            try:
                resolved_root = playbooks_dir.resolve(strict=True)
                resolved_candidate = candidate.resolve(strict=True)
                resolved_candidate.relative_to(resolved_root)
            except (OSError, ValueError):
                return (
                    None,
                    f"playbook {name!r} resolves outside playbooks root (symlink escape blocked)",
                )
            # Raised, not returned as a message: it is a refusal of a file that resolved,
            # never a reason to look for another (ADR-0088 Amendment 2).
            from lionagi._lionagi_dir_trust import check_lionagi_dir

            check_lionagi_dir("playbook", candidate, d)
            _warn_if_shadowing_plugin_playbook(name)
            _warn_if_shadowing_global_playbook(name, d)
            return candidate, None

    plugin_path = _resolve_plugin_playbook_path(name)
    if plugin_token and plugin_part == _GLOBAL_PLAYBOOK_PREFIX:
        if plugin_path is None:
            return _resolve_global_playbook_path(playbook_part)
        if _global_playbook_file(playbook_part).is_file():
            from lionhub.orchestration.console import warn

            warn(
                f"playbook {name!r} names the playbook of the active plugin "
                f"{_GLOBAL_PLAYBOOK_PREFIX!r}; the global file "
                f"{_global_playbook_file(playbook_part)} is not used."
            )
    if plugin_path is not None:
        return plugin_path, None

    if plugin_token:
        return (
            None,
            f"playbook not found: plugin {plugin_part!r} is not active (no "
            "such plugin, or untrusted/disabled/incompatible), or does not "
            f"declare a playbook named {playbook_part!r}",
        )

    suggestions = list_playbooks()
    hint_text = (
        f" Available: {', '.join(suggestions[:10])}" if suggestions else " No playbooks found."
    )
    return None, f"playbook not found: {name!r}.{hint_text}"


def _parse_argument_hint(hint: str) -> dict:
    """Parse CC-style argument-hint string into an args schema."""
    import re

    schema: dict = {}
    pattern = re.compile(r"\[--([a-zA-Z][a-zA-Z0-9_-]*)(?:\s+([A-Z_][A-Z0-9_]*))?\]")
    for match in pattern.finditer(hint or ""):
        flag_name = match.group(1).replace("-", "_")
        value_placeholder = match.group(2)
        if value_placeholder is None:
            schema[flag_name] = {"type": "bool", "default": False}
        else:
            schema[flag_name] = {"type": "str", "default": None}
    return schema


def _coerce_arg_value(name: str, value, type_str: str):
    if value is None:
        return None, None
    if type_str == "bool":
        return bool(value), None
    if type_str == "str":
        return str(value), None
    try:
        if type_str == "int":
            return int(value), None
        if type_str == "float":
            return float(value), None
    except (TypeError, ValueError):
        return (
            None,
            f"arg --{name.replace('_', '-')} expected {type_str}, got {value!r}",
        )
    return value, None


def _playbook_bindings(
    args: argparse.Namespace, spec: dict, forwarded: dict | None, *, strict: bool
) -> tuple[dict, set[str]]:
    import math

    projected = getattr(args, "_playbook_args_schema", None)
    schema = projected if projected is not None else _derive_args_schema_from_spec(spec)
    if strict and projected is not None:
        # The file may have changed since flag injection. Only the flags accepted
        # by the parser can supply custom values. Defaults come from this read.
        current = _derive_args_schema_from_spec(spec)
        if any(
            name not in current or field["type"] != current[name]["type"]
            for name, field in projected.items()
        ):
            raise ValueError("Playbook arguments changed after flag projection")
        schema = {name: current[name] for name in projected}

    if forwarded is not None:
        if any(getattr(args, name, None) is not None for name in projected or ()):
            raise ValueError("Cannot mix forwarded playbook arguments and custom flags")
        allowed = set(projected or ())
        if forwarded and getattr(args, "file", None):
            from lionhub.orchestration.schedule.action_validation import _reserved_flow_flags

            # File runs have declarations but no projected flags.
            reserved = _reserved_flow_flags()
            allowed = {name for name in schema if "--" + name.replace("_", "-") not in reserved}
        if not forwarded.keys() <= allowed:
            raise ValueError("Undeclared forwarded playbook argument")
        if "input" in forwarded and args.prompt is not None:
            raise ValueError("Conflicting playbook input")

    values = {}
    for name, field in schema.items():
        if field.get("default") is not None:
            values[name] = field["default"]
        if forwarded is not None:
            raw = forwarded.get(name)
        elif strict and projected is None:
            # A file has defaults but no injected custom flags.
            continue
        else:
            raw = getattr(args, name, None)
        if raw is None:
            continue
        kind = field.get("type", "str")
        if forwarded is not None:
            if kind == "bool":
                if str(raw).lower() not in ("true", "false"):
                    raise ValueError(f"Expected boolean playbook argument {name!r}")
                raw = str(raw).lower() == "true"
            elif isinstance(raw, bool):
                raise ValueError(f"Unexpected boolean playbook argument {name!r}")
            else:
                raw = str(raw)
        value, err = _coerce_arg_value(name, raw, kind)
        if forwarded is not None and (err or isinstance(value, float) and not math.isfinite(value)):
            raise ValueError(f"Invalid playbook argument {name!r}")
        if err:
            raise ValueError(err)
        values[name] = value
    return values, set(schema)


def _load_flow_spec(path: str) -> dict | None:
    try:
        return load_flow_spec(path)
    except ValueError as exc:
        log_error(str(exc))
        return None


def _interpolate_prompt(
    template: str,
    positional: str | None,
    playbook_args: dict,
    *,
    strict: bool = False,
    declared: set[str] | None = None,
) -> str:
    """Interpolate identifiers once; preserve unresolved legacy placeholders with a warning."""
    from lionhub.orchestration.console import warn
    from lionhub.orchestration.flow._templates import _placeholder_names, _render_prompt

    if not template:
        return positional or ""
    ctx = dict(playbook_args)
    if positional is not None:
        ctx["input"] = positional
    names = _placeholder_names(template)
    if not names and positional is not None:
        return template + "\n\n" + positional
    declared = (set(ctx) if declared is None else declared) | {"input"}
    for name in sorted(names - (declared & ctx.keys())):
        reason = "undeclared" if name not in declared else "unbound"
        message = f"{reason} playbook placeholder {name!r}"
        if strict:
            raise ValueError(message)
        warn(message)
    return _render_prompt(template, {name: str(ctx[name]) for name in names & ctx.keys()})


def _check_assembled_prompt(prompt: str) -> str | None:
    """Measure the prompt that will run, not the one it was written from.

    A spec's prompt field is checked at file-read time, but that's a
    template — substituting the caller's positional and the playbook's
    arguments afterward can make the result far longer than the text that
    passed. Uses the same length bound as the spec-field check, deliberately:
    a larger bound here would let an assembled prompt pass while the
    template it came from would not have.
    """
    if len(prompt) > MAX_SPEC_PROMPT_CHARS:
        return (
            f"assembled prompt exceeds maximum length of {MAX_SPEC_PROMPT_CHARS} "
            f"characters (got {len(prompt)})"
        )
    return None


def _resolve_model_and_prompt(query: list[str]) -> tuple[str | None, str | None] | None:
    """Assign a 0-2 token positional bucket to (model, prompt), mirroring the
    `li agent` [MODEL] PROMPT convention: one token is the prompt, two are
    (model, prompt). Returns None (after logging) for >2 positionals.
    """
    if len(query) > 2:
        log_error(
            "too many positional arguments — expected [MODEL] PROMPT. "
            "Did you forget to quote the prompt?"
        )
        return None
    if len(query) == 2:
        return query[0], query[1]
    if len(query) == 1:
        return None, query[0]
    return None, None


def _run_orch_command(coro, *, verbose: bool, extra_handlers: tuple = ()) -> tuple[object, int]:
    """Run an orchestration coroutine, map shared exceptions to exit codes.

    Returns (result, exit_code). extra_handlers is a tuple of (ExcType,
    exit_code) pairs checked before the shared map, for pattern-specific
    exceptions without repeating the common mapping.
    """
    try:
        result = run_async(coro)
    except (TimeoutError, LionTimeoutError) as e:
        log_error(str(e))
        return None, EXIT_CODE_BY_STATUS["timed_out"]
    except KeyboardInterrupt:
        return None, EXIT_CODE_BY_STATUS["aborted"]
    except NestedAgentRefusedError as exc:
        log_error(str(exc))
        return None, EXIT_CODE_BY_STATUS["failed"]
    except BaseException as exc:
        for exc_type, code in extra_handlers:
            if isinstance(exc, exc_type):
                log_error(str(exc))
                return None, code
        if is_cancelled(exc):
            return None, EXIT_CODE_BY_STATUS["cancelled"]
        raise
    return result, 0


def _warn_resume_on_timeout_is_inert(args: argparse.Namespace) -> None:
    """Tell a caller that passed ``--resume-on-timeout`` that nothing reads it.

    Neither orchestrate command implements the auto-resume contract, so the
    value is discarded. That is invisible from the outside: the run succeeds
    and nothing in its output suggests the option did nothing, which is why
    the only honest moment to say so is before the work starts. The option is
    still accepted, because invocations that pass it parse today and would
    fail outright if it were simply deleted.
    """
    if not getattr(args, "resume_on_timeout", False):
        return

    import warnings

    from lionhub.orchestration.console import warn

    message = (
        "--resume-on-timeout has no effect on `li orchestrate "
        f"{args.orch_command}` and will be removed in a future release. "
        "Only `li agent` implements it."
    )
    warnings.warn(message, DeprecationWarning, stacklevel=2)
    warn(message)


def _load_checked_graph(args: argparse.Namespace):
    """Load and check ``--graph`` the way ``flow.submit`` does, or log the refusal.

    Returns the graph, or None after logging why it is refused. A run the server submitted
    reads the copy the server accepted (``--graph-submit-snapshot``) and records the path
    the caller named and where it resolved, never the copy's own path.
    """
    from lionhub.orchestration.console import progress
    from lionhub.orchestration.flow.graph import (
        FlowGraphError,
        check_graph,
        check_graph_commands,
        check_graph_models,
        check_graph_seeds,
        graph_flag_refusal,
        load_graph,
    )

    refusal = graph_flag_refusal(
        playbook=getattr(args, "playbook", None),
        file=getattr(args, "file", None),
        reactive=getattr(args, "reactive", None),
        resume=getattr(args, "resume", None),
        with_synthesis=getattr(args, "with_synthesis", False),
        bare=getattr(args, "bare", False),
    )
    if refusal is not None:
        log_error(refusal)
        return None
    snapshot = getattr(args, "graph_submit_snapshot", None)
    try:
        if snapshot is not None:
            source = load_graph(
                snapshot,
                given_path=args.graph,
                resolved=getattr(args, "graph_submit_resolved", None),
            )
        else:
            source = load_graph(args.graph)
        check_graph(source, cwd=getattr(args, "cwd", None), max_ops=args.max_ops or 0)
        source = check_graph_models(source, cwd=getattr(args, "cwd", None))
        source = check_graph_commands(source)
        source = check_graph_seeds(source)
    except FlowGraphError as exc:
        log_error(str(exc))
        return None
    for node_id, answer in source.availability.items():
        # A node that names no model has no model to name here; its plan entry says why.
        if answer["availability"] not in ("available", "not_checked"):
            progress(
                f"node {node_id!r}: model {answer['model']!r} availability not verified "
                f"({answer['reason']})."
            )
    return source


@auto_register(
    area="orchestrate",
    cli=CliDeclaration(seed="orchestrate", parser_factory=add_orchestrate_subparser),
)
def run_orchestrate(args: argparse.Namespace) -> int:
    _warn_resume_on_timeout_is_inert(args)
    if args.orch_command == "fanout":
        resolved = _resolve_model_and_prompt(getattr(args, "query", None) or [])
        if resolved is None:
            return 1
        args.model, args.prompt = resolved

        # Naming neither model nor agent defaults to the orchestrator profile
        # (setup_orchestration); a prompt is still required regardless.
        if not args.prompt:
            log_error("prompt is required")
            return 1

        prompt_err = _check_assembled_prompt(args.prompt)
        if prompt_err is not None:
            log_error(prompt_err)
            return 1

        synth = args.with_synthesis
        with_synthesis = synth is not False
        synthesis_model = synth if isinstance(synth, str) else None

        output, rc = _run_orch_command(
            _run_fanout(
                model_spec=args.model or "",
                prompt=args.prompt,
                num_workers=args.num_workers,
                workers_str=args.workers,
                with_synthesis=with_synthesis,
                synthesis_model=synthesis_model,
                synthesis_prompt=args.synthesis_prompt,
                max_concurrent=args.max_concurrent,
                yolo=args.yolo,
                bypass=getattr(args, "bypass", False),
                verbose=args.verbose,
                effort=args.effort,
                theme=args.theme,
                output_format=args.output,
                save_dir=args.save,
                team_name=args.team_mode,
                cwd=args.cwd,
                timeout=args.timeout,
                agent_name=args.agent,
                fast=getattr(args, "fast", False),
                playbook_name=getattr(args, "playbook", None),
                invocation_id=getattr(args, "invocation", None),
                project=getattr(args, "project", None),
                pack=getattr(args, "pack", None),
                notify=getattr(args, "notify", None),
                notify_sender=getattr(args, "notify_sender", None),
                correlation_id=getattr(args, "correlation_id", None),
                mcp_config=getattr(args, "mcp_config", None),
                no_mcp_config=getattr(args, "no_mcp_config", False),
                **(
                    {"mcp_submit_snapshot": args.mcp_submit_snapshot}
                    if getattr(args, "mcp_submit_snapshot", None) is not None
                    else {}
                ),
            ),
            verbose=args.verbose,
            # planning produced no usable assignments — fail loud with actionable message
            extra_handlers=((FanoutPlanError, EXIT_CODE_BY_STATUS["failed"]),),
        )
        if rc != 0:
            return rc
        fanout_result, fanout_terminal_status = output
        if not args.verbose:
            print(fanout_result)
        return EXIT_CODE_BY_STATUS.get(fanout_terminal_status, 0)

    if args.orch_command == "flow":
        from lionhub.orchestration.flow.spec import _ApprovedPlaybook

        approved = vars(args).get("playbook.approved")
        if approved is not None and (
            not isinstance(approved, _ApprovedPlaybook)
            or getattr(args, "playbook", None) != approved.qualified_name
            or getattr(args, "file", None) is not None
            or getattr(args, "resume", None) is not None
            or getattr(args, "graph", None) is not None
        ):
            log_error("Expected a fresh run of the approved playbook")
            return 1
        forwarded = vars(args).get("playbook.args")
        if forwarded is not None and (
            not (getattr(args, "playbook", None) or getattr(args, "file", None))
            or getattr(args, "resume", None)
            or getattr(args, "graph", None) is not None
        ):
            log_error("Forwarded arguments require a fresh playbook or file run")
            return 1
        graph_source = None
        if getattr(args, "graph", None) is not None:
            graph_source = _load_checked_graph(args)
            if graph_source is None:
                return 1
        elif (
            getattr(args, "graph_submit_snapshot", None) is not None
            or getattr(args, "graph_submit_resolved", None) is not None
        ):
            log_error("--graph-submit-snapshot and --graph-submit-resolved need --graph")
            return 1

        resume_target = getattr(args, "resume", None)
        if resume_target:
            flow_result, rc = _run_orch_command(
                _resume_flow(
                    resume_target,
                    allow_degraded_context=getattr(args, "allow_degraded_context", False),
                    retry_failed=getattr(args, "retry_failed", False),
                    dry_run=args.dry_run,
                    show_graph=getattr(args, "show_graph", False),
                    notify=getattr(args, "notify", None),
                    notify_sender=getattr(args, "notify_sender", None),
                    correlation_id=getattr(args, "correlation_id", None),
                ),
                verbose=args.verbose,
                extra_handlers=((FlowResumeError, EXIT_CODE_BY_STATUS["failed"]),),
            )
            if rc != 0:
                return rc
            output, terminal_status = flow_result
            if not args.verbose:
                print(output)
            return EXIT_CODE_BY_STATUS.get(terminal_status, 0)

        resolved = _resolve_model_and_prompt(getattr(args, "query", None) or [])
        if resolved is None:
            return 1
        args.model, args.prompt = resolved

        playbook_name = getattr(args, "playbook", None)
        playbook_artifacts: dict | None = None
        playbook_resolution: dict | None = None
        github_pr = None
        file_spec = getattr(args, "file", None)
        if playbook_name and file_spec:
            log_error("pass either -p/--playbook or -f/--file, not both")
            return 1
        if playbook_name:
            if approved is not None:
                resolved_path = approved.path
            else:
                resolved_path, resolve_err = _resolve_playbook_path(playbook_name)
                if resolve_err is not None:
                    log_error(resolve_err)
                    return 1
            file_spec = str(resolved_path)
            playbook_resolution = _playbook_resolution(playbook_name, resolved_path)

        if file_spec:
            spec = approved.spec if approved is not None else _load_flow_spec(file_spec)
            if spec is None:
                return 1
            spec_err = _validate_spec_fields(spec)
            if spec_err is not None:
                log_error(spec_err)
                return 1

            playbook_artifacts = spec.get("artifacts")

            if "args" in spec:
                schema_err = _validate_args_schema(spec["args"])
                if schema_err is not None:
                    log_error(schema_err)
                    return 1
            strict = forwarded is not None or spec.get("strict_args", False)
            try:
                playbook_ctx, declared = _playbook_bindings(args, spec, forwarded, strict=strict)
            except ValueError as exc:
                log_error(str(exc))
                return 1

            if args.model and args.prompt is None and (spec.get("model") or spec.get("agent")):
                args.prompt = args.model
                args.model = None
            if args.model is None and "model" in spec:
                args.model = spec["model"]
            if args.agent is None and spec.get("agent"):
                args.agent = spec["agent"]
            if spec.get("github_pr") is not None:
                # Fetched here, under this process's GitHub sign-in, so the run's agents
                # get the pull request as text and never need GitHub access themselves.
                from ._github_pr import GithubPrError, fetch_pull_request, resolve_target

                try:
                    github_pr = resolve_target(spec["github_pr"], args.prompt, playbook_ctx)
                    pr_meta, pr_diff = fetch_pull_request(github_pr)
                except GithubPrError as exc:
                    log_error(str(exc))
                    return 1
                playbook_ctx["pr_meta"] = pr_meta
                playbook_ctx["pr_diff"] = pr_diff
            if spec.get("prompt"):
                try:
                    args.prompt = _interpolate_prompt(
                        spec["prompt"],
                        args.prompt,
                        playbook_ctx,
                        strict=strict,
                        declared=declared
                        | ({"pr_meta", "pr_diff"} if spec.get("github_pr") else set()),
                    )
                except ValueError as exc:
                    log_error(str(exc))
                    return 1
            if args.max_concurrent == 0 and spec.get("workers"):
                args.max_concurrent = spec["workers"]
            if args.effort is None and spec.get("effort"):
                args.effort = spec["effort"]
            if args.with_synthesis is False and spec.get("with_synthesis"):
                args.with_synthesis = spec["with_synthesis"]
            if args.team_mode is None and spec.get("team_mode"):
                args.team_mode = spec["team_mode"]
            if getattr(args, "team_attach", None) is None and spec.get("team_attach"):
                args.team_attach = spec["team_attach"]
            if args.max_ops == 0:
                spec_cap = spec.get("max_ops") or spec.get("max_agents")
                if spec_cap:
                    args.max_ops = spec_cap
            if not args.bare and spec.get("bare"):
                args.bare = True
            if not args.dry_run and spec.get("dry_run"):
                args.dry_run = True
            if not getattr(args, "show_graph", False) and spec.get("show_graph"):
                args.show_graph = True
            if getattr(args, "reactive", None) is None and spec.get("reactive") is not None:
                args.reactive = spec["reactive"]
            if getattr(args, "pack", None) is None and spec.get("pack"):
                args.pack = spec["pack"]
            if args.save is None and spec.get("save"):
                args.save = spec["save"]
            if spec.get("critic_model"):
                pass  # reserved for future use

        if args.model and not args.prompt and args.agent:
            args.prompt = args.model
            args.model = None

        # Naming neither model nor agent defaults to the orchestrator profile
        # (setup_orchestration); a prompt is still required, unless a written graph
        # gives every node its own.
        if not args.prompt and graph_source is None:
            log_error("prompt is required (positional or via -f spec file)")
            return 1

        prompt_err = _check_assembled_prompt(args.prompt) if args.prompt else None
        if prompt_err is not None:
            log_error(prompt_err)
            return 1

        if args.team_mode is not None and getattr(args, "team_attach", None) is not None:
            log_error("--team-mode and --team-attach are mutually exclusive")
            return 1

        if args.save is not None:
            from pathlib import Path as _Path

            _resolved_save = _Path(args.save).expanduser().resolve()
            _safe_save = False
            for _root in (_Path.cwd().resolve(), _Path.home().resolve()):
                try:
                    _resolved_save.relative_to(_root)
                    _safe_save = True
                    break
                except ValueError:
                    pass
            if not _safe_save:
                log_error(
                    f"save path {str(_resolved_save)!r} escapes allowed roots "
                    f"(must be under cwd or home)"
                )
                return 1

        background = getattr(args, "background", False)
        if background and not args.save:
            log_error("--background requires --save")
            return 1

        if background:
            # The detached run checks again, but if this process exits first, that run has left
            # the process tree that shows it runs inside an agent (ADR-0133 D7).
            try:
                refuse_nested_agent()
            except NestedAgentRefusedError as exc:
                log_error(str(exc))
                return EXIT_CODE_BY_STATUS["failed"]
            if getattr(args, "invocation", None) is not None:
                _unused, validation_rc = _run_orch_command(
                    _validate_flow_invocation(args.invocation),
                    verbose=args.verbose,
                    extra_handlers=((FlowPlanError, EXIT_CODE_BY_STATUS["failed"]),),
                )
                if validation_rc:
                    return validation_rc
            import os as _os
            import subprocess
            import uuid as _uuid
            from pathlib import Path as _Path

            from lionhub.orchestration.flow.workspace_files import open_replacing

            bg_session_id = str(_uuid.uuid4())
            bg_args = [a for a in sys.argv[1:] if a != "--background"]
            log_root = _Path(args.save).expanduser()
            log_root.mkdir(parents=True, exist_ok=True)
            log_path = log_root / "flow.log"
            bg_env = {**_os.environ, "LIONAGI_SESSION_ID": bg_session_id}
            # The --save directory may be one an earlier run's worker could write: the log
            # replaces what stands under its name rather than writing through it.
            with open(open_replacing(log_path), "w") as log_f:
                proc = subprocess.Popen(  # noqa: S603
                    [sys.executable, "-m", "lionhub.serve.cli", *bg_args],
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    env=bg_env,
                )
            hint(f"Flow running in background (PID {proc.pid})")
            hint(f"Session: {bg_session_id}  →  li monitor {bg_session_id[:8]}")
            hint(f"Output: {log_path}")
            return 0

        synth = args.with_synthesis
        with_synthesis = synth is not False
        synthesis_model = synth if isinstance(synth, str) else None

        flow_result, rc = _run_orch_command(
            _run_flow(
                model_spec=args.model or "",
                prompt=args.prompt or "",
                with_synthesis=with_synthesis,
                synthesis_model=synthesis_model,
                max_concurrent=args.max_concurrent,
                yolo=args.yolo,
                bypass=getattr(args, "bypass", False),
                verbose=args.verbose,
                effort=args.effort,
                theme=args.theme,
                output_format=args.output,
                save_dir=args.save,
                team_name=args.team_mode,
                team_attach=getattr(args, "team_attach", None),
                team_max_rounds=getattr(args, "team_max_rounds", 2),
                cwd=args.cwd,
                timeout=args.timeout,
                agent_name=args.agent,
                bare=args.bare,
                workers_str=args.workers,
                max_ops=args.max_ops,
                dry_run=args.dry_run,
                show_graph=getattr(args, "show_graph", False),
                # A written graph's topology is fixed at submit, so it grows nothing.
                reactive_spec=(
                    "off" if graph_source is not None else getattr(args, "reactive", None) or "all"
                ),
                fast=getattr(args, "fast", False),
                playbook_name=playbook_name,
                playbook_artifacts=playbook_artifacts,
                playbook_resolution=playbook_resolution,
                invocation_id=getattr(args, "invocation", None),
                project=getattr(args, "project", None),
                pack=getattr(args, "pack", None),
                notify=getattr(args, "notify", None),
                notify_sender=getattr(args, "notify_sender", None),
                correlation_id=getattr(args, "correlation_id", None),
                mcp_config=getattr(args, "mcp_config", None),
                no_mcp_config=getattr(args, "no_mcp_config", False),
                **(
                    {"mcp_submit_snapshot": args.mcp_submit_snapshot}
                    if getattr(args, "mcp_submit_snapshot", None) is not None
                    else {}
                ),
                **({"graph_source": graph_source} if graph_source is not None else {}),
            ),
            verbose=args.verbose,
            # planning produced no usable DAG — fail loud with actionable message
            extra_handlers=((FlowPlanError, EXIT_CODE_BY_STATUS["failed"]),),
        )
        if rc != 0:
            return rc
        output, terminal_status = flow_result
        if not args.verbose:
            print(output)
        if github_pr is not None and github_pr.comment != "none" and not args.dry_run:
            if terminal_status != "completed":
                log_error(
                    f"github-pr: the run ended {terminal_status}; nothing was posted to "
                    f"{github_pr.pr}"
                )
            else:
                from ._github_pr import GithubPrError, post_review

                try:
                    post_review(github_pr, output)
                except GithubPrError as exc:
                    log_error(str(exc))
                    return EXIT_CODE_BY_STATUS["failed"]
                hint(f"Review posted to pull request {github_pr.pr}")
        return EXIT_CODE_BY_STATUS.get(terminal_status, 0)

    if args.orch_command == "ctl":
        if args.ctl_command == "status":
            from lionhub.serve.cli.status import run_ctl_status

            return run_ctl_status(args)
        if args.ctl_command == "pause":
            from ._control import run_ctl_pause

            return run_ctl_pause(args)
        if args.ctl_command == "resume":
            from ._control import run_ctl_resume

            return run_ctl_resume(args)
        if args.ctl_command == "msg":
            from ._control import run_ctl_msg

            return run_ctl_msg(args)
        if args.ctl_command == "resolve":
            from ._control import run_ctl_resolve

            return run_ctl_resolve(args)
        log_error(f"Unknown ctl command: {args.ctl_command}")
        return 1

    log_error(f"Unknown orchestrate command: {args.orch_command}")
    return 1
