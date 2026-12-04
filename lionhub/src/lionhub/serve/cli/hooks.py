# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`li hooks` — import Claude Code / Codex hook configs; trust imported hook commands.

``li hooks import claude|codex [path]`` translates a foreign hooks config
into the project's ``.lionagi/settings.yaml`` ``hooks_external:`` block,
tagging every entry it writes with ``source: imported:<harness>`` so the
loader's trust gate (see ``lionhub.hooks.external``) applies to it. This is a
one-shot import, not a live read: editing the foreign config afterward has no
effect until ``li hooks import`` runs again.

``li hooks trust`` lists every imported command hook that has no matching
trust record yet and, on confirmation, records a content-pinned approval for
each into the user settings file's ``trusted_hook_commands`` list --
the same file/key the loader reads at execution time. Each record pins the
argv hash, the resolved absolute executable path, AND a sha256 digest of
that executable's bytes (``lionhub.hooks.external.compute_trust_record``):
a prior approval does not carry over if the command later resolves to a
different executable, or that executable's contents change, even when the
argv is unchanged.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
from pathlib import Path
from typing import Any

from lionhub.hooks.dispatch import (
    add_run_arguments,
    is_dispatcher_command,
    project_settings_record,
    run_hooks_dispatch,
    settings_fault,
)
from lionhub.orchestration.console import log_error
from lionhub.serve.cli.registration import CliDeclaration, auto_register

__all__ = ("add_hooks_subparser", "run_hooks")

# Characters that only have meaning under a shell -- a command string
# containing any of these cannot be safely tokenized into an argv vector, and
# is rejected-with-reason rather than reinterpreted (Dv1-3: LionAGI executes
# argv vectors only, never a shell).
_SHELL_METACHARACTERS = re.compile(r"""[|&;<>$`\\"'*?\[\]{}~#!\n]""")

# `os.O_DIRECTORY`/`os.O_NOFOLLOW` are POSIX-only and do not exist on Windows'
# `os` module -- referencing either raises `AttributeError` there. Gate the
# fd-anchored symlink-proof directory walk on this and fall back to a weaker
# (but still fail-closed) check on platforms without them.
_POSIX_FD_WALK = hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")

_DEFAULT_CONFIG_PATH = {
    "claude": ".claude/settings.json",
    "codex": ".codex/hooks.json",
}


def add_hooks_subparser(subparsers: argparse._SubParsersAction) -> None:
    hooks = subparsers.add_parser(
        "hooks",
        help="Import Claude Code / Codex hook configs; trust imported hook commands.",
        description=(
            "`li hooks import` translates a foreign hooks config into this "
            "project's `.lionagi/settings.yaml` `hooks_external:` block. "
            "`li hooks trust` records approval (content-hashed argv) for the "
            "imported commands so they are allowed to execute."
        ),
    )
    hooks_sub = hooks.add_subparsers(dest="hooks_command", required=True)

    imp = hooks_sub.add_parser(
        "import",
        help="Translate a Claude Code / Codex hooks config into hooks_external:.",
    )
    imp.add_argument(
        "source",
        choices=("claude", "codex"),
        help=(
            "Which harness wrote the config being imported: 'claude' for Claude Code's "
            "settings.json shape, 'codex' for the Codex hooks.json shape."
        ),
    )
    imp.add_argument(
        "path",
        nargs="?",
        default=None,
        help=(
            "Config file to read. Defaults to .claude/settings.json or .codex/hooks.json under "
            "the project directory, matching the source given."
        ),
    )
    imp.add_argument(
        "--cwd",
        default=None,
        help=(
            "Project whose .lionagi/settings.yaml receives the imported hooks, and where the "
            "default config path is looked up (defaults to the current directory)."
        ),
    )

    trust = hooks_sub.add_parser(
        "trust",
        help="List and approve pending imported hook commands (hash-pinned).",
    )
    trust.add_argument(
        "--cwd",
        default=None,
        help=(
            "Project whose imported hook commands are listed and approved "
            "(defaults to the current directory)."
        ),
    )
    trust.add_argument(
        "--yes",
        action="store_true",
        help="Record trust without an interactive confirmation prompt.",
    )
    trust.add_argument(
        "--from",
        dest="from_path",
        default=None,
        help=(
            "Absolute path of a Claude Code settings.json or Codex hooks.json that was never "
            "imported, such as a file an agent submission names as hooks_from. Its hook "
            "commands are listed and approved as they resolve from --cwd, the directory the "
            "leg will run in. Requires --format."
        ),
    )
    trust.add_argument(
        "--format",
        dest="from_format",
        choices=("claude", "codex"),
        default=None,
        help="The shape of the --from file: claude for settings.json, codex for hooks.json.",
    )
    trust.add_argument(
        "--project",
        action="store_true",
        help=(
            "Trust the project's .lionagi/settings.yaml, as it is now, for `li hooks run`: its "
            "hooks_external entries run in harness sessions until the file changes."
        ),
    )

    run = hooks_sub.add_parser(
        "run",
        help="Answer a Claude Code or Codex hook event from hooks_external (reads stdin).",
        description=(
            "Name `li hooks run <event> --harness claude|codex` as a harness's hook command. "
            "It runs the hooks_external entries registered for the event and answers the "
            "harness once for all of them."
        ),
    )
    add_run_arguments(run)


def _tokenize_command(command: Any) -> tuple[list[str] | None, str | None]:
    """Return ``(argv, None)`` on success, or ``(None, reason)`` on rejection.

    A list-form command is validated directly (must already be a non-empty
    argv list of non-empty strings). A string-form command is tokenized with
    ``shlex.split`` only when it contains no shell metacharacters; anything
    else is rejected rather than heuristically reinterpreted.
    """
    from lionhub.hooks.external import ExternalHookConfigError, validate_argv

    if isinstance(command, list):
        try:
            return validate_argv(command), None
        except ExternalHookConfigError as exc:
            return None, str(exc)
    if isinstance(command, str):
        if _SHELL_METACHARACTERS.search(command):
            return (
                None,
                f"command {command!r} contains shell metacharacters; cannot "
                "translate to an argv vector without a shell",
            )
        tokens = shlex.split(command)
        if not tokens:
            return None, f"command {command!r} tokenized to an empty argv"
        return tokens, None
    return None, f"command must be a string or an argv list, got {command!r}"


def _translate_config(
    data: dict[str, Any], *, source_label: str
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Translate a foreign ``{"hooks": {...}}`` config into ``hooks_external``
    matcher-group entries, plus a per-entry report line (imported or
    rejected-with-reason).
    """
    from lionhub.hooks.external import SUPPORTED_EVENTS

    hooks_block = data.get("hooks", {}) if isinstance(data, dict) else None
    if not isinstance(hooks_block, dict):
        return {}, ["rejected: top-level 'hooks' key is missing or not a mapping; nothing imported"]

    external: dict[str, list[dict[str, Any]]] = {}
    report: list[str] = []

    for event, matcher_groups in hooks_block.items():
        if event not in SUPPORTED_EVENTS:
            report.append(f"rejected [{event}]: no LionAGI seam for this event (unmappable)")
            continue
        if not isinstance(matcher_groups, list):
            matcher_groups = [matcher_groups]
        for group in matcher_groups:
            if not isinstance(group, dict):
                report.append(f"rejected [{event}]: matcher group must be a mapping, got {group!r}")
                continue
            matcher = group.get("matcher")
            hook_specs = group.get("hooks", [])
            if not isinstance(hook_specs, list):
                hook_specs = [hook_specs]
            translated: list[dict[str, Any]] = []
            for spec in hook_specs:
                if not isinstance(spec, dict):
                    report.append(f"rejected [{event}]: hook entry must be a mapping, got {spec!r}")
                    continue
                hook_type = spec.get("type", "command")
                if hook_type != "command":
                    report.append(
                        f"rejected [{event}] matcher={matcher!r}: handler type "
                        f"{hook_type!r} not supported (v1 executes only 'command')"
                    )
                    continue
                if is_dispatcher_command(spec.get("command")):
                    report.append(
                        f"rejected [{event}] matcher={matcher!r}: the command is `li hooks run`, "
                        "lionagi's own dispatcher; imported, each dispatch would start another"
                    )
                    continue
                argv, reason = _tokenize_command(spec.get("command"))
                if argv is None:
                    report.append(f"rejected [{event}] matcher={matcher!r}: {reason}")
                    continue
                entry: dict[str, Any] = {
                    "type": "command",
                    "command": argv,
                    "source": f"imported:{source_label}",
                }
                if "timeout" in spec:
                    entry["timeout"] = spec["timeout"]
                translated.append(entry)

                note = (
                    f"imported [{event}] matcher={matcher!r} argv={argv}; verify against profile v1"
                )
                if event == "UserPromptSubmit" and source_label == "codex":
                    note += (
                        " (divergence: Codex's UserPromptSubmit schema requires "
                        "transcript_path/turn_id, which LionAGI omits when absent)"
                    )
                if event in ("PreToolUse", "PostToolUse") and matcher:
                    note += (
                        " (divergence: matcher names a harness tool name -- confirm a "
                        "LionAGI tool is registered under this exact name)"
                    )
                if isinstance(spec.get("command"), str):
                    note += (
                        " (divergence: translated from a shell-string command to an argv vector)"
                    )
                report.append(note)
            if translated:
                group_entry: dict[str, Any] = {"hooks": translated}
                if matcher is not None:
                    group_entry = {"matcher": matcher, "hooks": translated}
                external.setdefault(event, []).append(group_entry)

    return external, report


def _run_import(source: str, path: str | None, cwd: str | None) -> int:
    import yaml

    project_dir = Path(cwd) if cwd else Path.cwd()
    config_path = Path(path) if path else project_dir / _DEFAULT_CONFIG_PATH[source]
    if not config_path.is_file():
        log_error(f"no config file found at {config_path}")
        return 1

    try:
        data = json.loads(config_path.read_text())
    except json.JSONDecodeError as exc:
        log_error(f"could not parse {config_path} as JSON: {exc}")
        return 1
    except OSError as exc:
        log_error(f"could not read {config_path}: {exc}")
        return 1

    external, report = _translate_config(data, source_label=source)

    lionagi_dir = project_dir / ".lionagi"
    settings_path = lionagi_dir / "settings.yaml"
    if settings_path.is_symlink():
        log_error(
            f"refusing to write through a symlinked settings file: "
            f"{settings_path} -> {os.path.realpath(settings_path)}"
        )
        return 1
    existing: dict[str, Any] = {}
    if settings_path.is_file():
        loaded = yaml.safe_load(settings_path.read_text()) or {}
        if isinstance(loaded, dict):
            existing = loaded

    hooks_external = existing.get("hooks_external")
    if not isinstance(hooks_external, dict):
        hooks_external = {}
        existing["hooks_external"] = hooks_external

    imported_count = 0
    for event, groups in external.items():
        hooks_external.setdefault(event, [])
        hooks_external[event].extend(groups)
        imported_count += sum(len(g["hooks"]) for g in groups)

    if imported_count and _POSIX_FD_WALK:
        # The real guard: project_dir is opened once as a trusted anchor and
        # every subsequent component is opened relative to its fd with
        # O_NOFOLLOW, so a symlink at ANY intermediate component fails the
        # open instead of being silently followed outside the project.
        root_fd = os.open(str(project_dir), os.O_RDONLY | os.O_DIRECTORY)
        lion_fd = None
        try:
            try:
                lion_fd = os.open(
                    ".lionagi", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd
                )
            except FileNotFoundError:
                os.mkdir(".lionagi", dir_fd=root_fd)
                lion_fd = os.open(
                    ".lionagi", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd
                )
            except OSError:
                log_error(
                    f"refusing to write through a symlinked .lionagi directory: "
                    f"{lionagi_dir} -> {os.path.realpath(lionagi_dir)}"
                )
                return 1

            try:
                fd = os.open(
                    "settings.yaml",
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                    0o644,
                    dir_fd=lion_fd,
                )
            except OSError as exc:
                if settings_path.is_symlink():
                    log_error(
                        f"refusing to write through a symlinked settings file: "
                        f"{settings_path} -> {os.path.realpath(settings_path)}"
                    )
                    return 1
                log_error(f"could not open {settings_path} for writing: {exc}")
                return 1
            with os.fdopen(fd, "w") as f:
                yaml.safe_dump(existing, f, sort_keys=False, allow_unicode=True)
        finally:
            if lion_fd is not None:
                os.close(lion_fd)
            os.close(root_fd)
    elif imported_count:
        # Non-POSIX fallback (e.g. Windows, no O_NOFOLLOW): refuse if either
        # path component is a symlink and require the resolved `.lionagi`
        # realpath to still sit directly under the project root's realpath
        # (catches a junction/reparse point). Weaker than the POSIX walk —
        # check and write are not atomic — but the best available here.
        if lionagi_dir.is_symlink() or settings_path.is_symlink():
            log_error(
                f"refusing to write through a symlinked .lionagi path: "
                f"{lionagi_dir} -> {os.path.realpath(lionagi_dir)}"
            )
            return 1
        expected_lionagi_dir = os.path.join(os.path.realpath(project_dir), ".lionagi")
        if os.path.realpath(lionagi_dir) != expected_lionagi_dir:
            log_error(
                f"refusing to write through a redirected .lionagi directory: "
                f"{lionagi_dir} -> {os.path.realpath(lionagi_dir)}"
            )
            return 1
        try:
            lionagi_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log_error(f"could not create {lionagi_dir}: {exc}")
            return 1
        try:
            with open(settings_path, "w") as f:
                yaml.safe_dump(existing, f, sort_keys=False, allow_unicode=True)
        except OSError as exc:
            log_error(f"could not open {settings_path} for writing: {exc}")
            return 1

    for line in report:
        print(line)
    print(f"\nimported {imported_count} hook(s) from {config_path} -> {settings_path}")
    if imported_count:
        print("run `li hooks trust` to approve them before they will execute.")
    return 0


def _iter_untrusted_commands(
    project_dir: Path,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return ``(pending, rejected)``: pending trust candidates -- each
    carrying the full content-pinned trust record (argv hash, resolved
    executable path, content digest; see
    ``lionhub.hooks.external.compute_trust_record``) -- plus a report line
    per candidate that could not be validated or resolved.

    A malformed command (empty argv, a blank/non-string entry, ...) is
    rejected by ``validate_argv``. A syntactically valid command whose
    ``argv[0]`` cannot be resolved to an executable right now (missing file,
    not executable, not found on ``PATH``) is rejected too -- content pinning
    means an unresolvable command can never be hash-recorded as trusted.
    Neither ever reaches ``pending``.
    """
    import yaml

    settings_path = project_dir / ".lionagi" / "settings.yaml"
    if not settings_path.is_file():
        return [], []
    data = yaml.safe_load(settings_path.read_text()) or {}
    hooks_external = data.get("hooks_external", {}) if isinstance(data, dict) else {}
    if not isinstance(hooks_external, dict):
        return [], []
    return _untrusted_in_block(hooks_external, project_dir)


def _untrusted_in_block(
    hooks_external: dict[str, Any], project_dir: Path
) -> tuple[list[dict[str, Any]], list[str]]:
    """``(pending, rejected)`` for one ``hooks_external`` block, each command resolved from
    *project_dir*; see :func:`_iter_untrusted_commands`."""
    from lionhub.hooks.external import (
        ExternalHookConfigError,
        compute_trust_record,
        is_command_trusted,
        validate_argv,
    )

    pending: list[dict[str, Any]] = []
    rejected: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for event, groups in hooks_external.items():
        if not isinstance(groups, list):
            groups = [groups]
        for group in groups:
            if not isinstance(group, dict):
                continue
            hook_specs = group.get("hooks", [])
            if not isinstance(hook_specs, list):
                hook_specs = [hook_specs]
            for spec in hook_specs:
                if not isinstance(spec, dict):
                    continue
                source = spec.get("source")
                command = spec.get("command")
                if not source:
                    continue
                try:
                    validate_argv(command)
                except ExternalHookConfigError as exc:
                    rejected.append(f"[{event}] source={source!r} command={command!r}: {exc}")
                    continue
                try:
                    record = compute_trust_record(command, str(project_dir))
                except ExternalHookConfigError as exc:
                    rejected.append(f"[{event}] source={source!r} command={command!r}: {exc}")
                    continue
                if is_command_trusted(command, source=source, cwd=str(project_dir)):
                    continue
                key = (record["argv_hash"], record["resolved_path"], record["content_digest"])
                if key in seen:
                    continue
                seen.add(key)
                pending.append({"event": event, "command": command, "source": source, **record})
    return pending, rejected


def _untrusted_in_file(
    path: str, fmt: str, project_dir: Path
) -> tuple[list[dict[str, Any]], list[str]] | None:
    """``(pending, rejected)`` for the hook commands of a file that was never imported.

    The file is read and translated as an agent submission's ``hooks_from`` is (ADR-0048
    Amendment 1 H2, H3), so a command trusted here is the command a leg would carry. Prints
    the refusal and returns None when the file or one of its hook entries is refused.
    """
    from lionhub.hooks.hooks_from import HooksFromError, plan_carry, read_hooks_file

    try:
        hooks_file = read_hooks_file(path)
        plan = plan_carry(
            hooks_file.document,
            fmt=fmt,
            carry=["hooks"],
            source_path=hooks_file.resolved_path,
            leg_cwd=str(project_dir),
        )
    except HooksFromError as exc:
        print(f"refused: {exc}")
        return None
    return _untrusted_in_block(plan.hooks, project_dir)


def _run_trust(
    cwd: str | None,
    *,
    assume_yes: bool,
    from_path: str | None = None,
    from_format: str | None = None,
) -> int:
    from lionagi._lionagi_dir_trust import trust_step_refusal
    from lionagi.plugins._user_settings import read_user_settings, write_user_settings

    refusal = trust_step_refusal("hooks trust")
    if refusal is not None:
        log_error(refusal)
        return 1

    project_dir = Path(cwd) if cwd else Path.cwd()
    if from_path is None:
        if from_format is not None:
            print("--format needs --from")
            return 1
        pending, rejected = _iter_untrusted_commands(project_dir)
    else:
        if from_format is None:
            print("--from needs --format: claude or codex")
            return 1
        found = _untrusted_in_file(from_path, from_format, project_dir)
        if found is None:
            return 1
        pending, rejected = found
    for line in rejected:
        print(f"rejected {line}")
    if not pending:
        print("(no pending imported hook commands)")
        return 0

    print("The following imported hook commands are pending trust:")
    for p in pending:
        print(f"  [{p['event']}] source={p['source']} argv={p['command']} -> {p['resolved_path']}")

    if not assume_yes:
        answer = (
            input("\nTrust all of the above (content-pinned to their resolved executable)? [y/N] ")
            .strip()
            .lower()
        )
        if answer not in ("y", "yes"):
            print("not trusted.")
            return 1

    settings = read_user_settings()
    trusted = settings.get("trusted_hook_commands")
    if not isinstance(trusted, list):
        trusted = []
        settings["trusted_hook_commands"] = trusted

    added = 0
    for p in pending:
        record = {
            "argv_hash": p["argv_hash"],
            "resolved_path": p["resolved_path"],
            "content_digest": p["content_digest"],
        }
        if record not in trusted:
            trusted.append(record)
            added += 1
    write_user_settings(settings)
    print(f"trusted {added} command(s), content-pinned to their resolved executable.")
    return 0


def _hand_written_programs(settings_path: Path, project_dir: Path) -> list[str]:
    """Lines naming the files each hand-written ``hooks_external`` entry of the project settings
    runs: its program, and each later argument that names a file.

    The trust record pins the settings file and not these (ADR-0048 Amendment 3, P3). An
    imported entry (one with ``source``) is left out: D7 pins its executable on its own. Other
    arguments are not printed, since one can carry a value such as a token: each line counts the
    ones it leaves out, and the list ends by sending the reader to the file for them.
    """
    import yaml

    from lionhub.agent.settings import parse_external_hooks
    from lionhub.hooks.external import ExternalHookConfigError

    try:
        layer = yaml.safe_load(settings_path.read_bytes()) or {}
        block = layer.get("hooks_external") if isinstance(layer, dict) else None
        entries = parse_external_hooks(block, direction="harness") if block else []
    except OSError as exc:
        return [f"its hooks_external entries could not be read: {exc}"]
    except (ValueError, yaml.YAMLError, ExternalHookConfigError) as exc:
        return [f"its hooks_external entries could not be read: {settings_fault(exc)}"]

    def names_a_file(arg: str) -> bool:
        path = Path(arg) if os.path.isabs(arg) else project_dir / arg
        try:
            return path.is_file()
        except OSError:
            return False

    lines = []
    for entry in entries:
        if entry.get("source"):
            continue
        program, *rest = entry["command"]
        files = [arg for arg in rest if not arg.startswith("-") and names_a_file(arg)]
        shown = " ".join([program, *files])
        line = f"  {entry['event']} (matcher {entry['matcher'] or '*'}): {shown}"
        hidden = len(rest) - len(files)
        if hidden:
            line += f" ({hidden} more argument{'s' if hidden > 1 else ''} not shown)"
        lines.append(line)
    if lines:
        lines.insert(0, "Hand-written entries (no source) run these programs:")
        lines.append(
            "Arguments that name no file are not shown, since one can carry a value such as a "
            "token. Read the file for what each entry passes before answering."
        )
    return lines


def _trust_project(cwd: str | None, *, assume_yes: bool) -> int:
    """``li hooks trust --project``: record the project settings file for ``li hooks run``.

    The record names the file's resolved path and the SHA-256 of its content, kept in the
    user settings under ``trusted_hook_settings``; a record for the same path is replaced.
    """
    from lionagi._lionagi_dir_trust import trust_step_refusal
    from lionagi._settings import find_project_settings_file
    from lionagi.plugins._user_settings import locked_user_settings

    refusal = trust_step_refusal("hooks trust")
    if refusal is not None:
        log_error(refusal)
        return 1

    project_dir = Path(cwd) if cwd else Path.cwd()
    candidate = find_project_settings_file(project_dir)
    if candidate is None:
        print(f"no .lionagi/settings.yaml found for {project_dir}")
        return 1
    try:
        record = project_settings_record(candidate)
    except OSError as exc:
        log_error(f"cannot read {candidate}: {exc}")
        return 1

    print(f"{record['path']}\n  sha256 {record['sha256']}")
    for line in _hand_written_programs(Path(record["path"]), project_dir):
        print(line)
    print(
        "The record covers this settings file only: a program a hand-written entry names can "
        "change without the record noticing."
    )
    if not assume_yes:
        answer = (
            input(
                "\nLet `li hooks run` run this file's hooks_external entries until this file "
                "changes? [y/N] "
            )
            .strip()
            .lower()
        )
        if answer not in ("y", "yes"):
            print("not trusted.")
            return 1

    with locked_user_settings() as settings:
        records = settings.get("trusted_hook_settings")
        if not isinstance(records, list):
            records = []
        kept = [
            existing
            for existing in records
            if not (isinstance(existing, dict) and existing.get("path") == record["path"])
        ]
        settings["trusted_hook_settings"] = [*kept, record]
    print("trusted the project settings, pinned to their current content.")
    return 0


def _run_dispatch(args: argparse.Namespace) -> int:
    argv = [args.event, "--harness", args.harness, "--deadline", repr(args.deadline)]
    if args.cwd is not None:
        argv += ["--cwd", args.cwd]
    return run_hooks_dispatch(argv)


@auto_register(area="hooks", cli=CliDeclaration(seed="hooks", parser_factory=add_hooks_subparser))
def run_hooks(args: argparse.Namespace) -> int:
    if args.hooks_command == "import":
        return _run_import(args.source, args.path, args.cwd)
    if args.hooks_command == "run":
        return _run_dispatch(args)
    if args.hooks_command == "trust" and args.project:
        if args.from_path is not None or args.from_format is not None:
            print("--project does not take --from or --format")
            return 1
        return _trust_project(args.cwd, assume_yes=args.yes)
    if args.hooks_command == "trust":
        return _run_trust(
            args.cwd,
            assume_yes=args.yes,
            from_path=args.from_path,
            from_format=args.from_format,
        )
    log_error(f"unknown hooks subcommand: {args.hooks_command!r}")
    return 1
