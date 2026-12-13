# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Settings-driven terminal-callback handler. Resolves ``notify.on_terminal``
into a handler installable on a ``TerminalCallbackRegistry``; no
configuration shape ever reaches a shell. See docs/internals/runtime.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Literal, Protocol

from lionagi.ln import (
    aterminate_process_group,
    capture_group_witnesses,
    import_module,
    prepare_process_group_env,
)
from lionagi.ln._proc import (
    _close_group_launch,
    _end_abandoned_spawn,
    _spawn_in_group,
    env_without_state_db_url,
)
from lionagi.ln.concurrency import CancelScope, get_cancelled_exc_class
from lionagi.ln.concurrency.errors import shield_quietly
from lionagi.settings import merge_settings_layers, settings_layers

from .callbacks import (
    DEFAULT_TERMINAL_CALLBACKS,
    EXECUTION_ENTITY_KINDS,
    HANDLER_BUDGET_SECONDS,
    SCHEMA_VERSION,
    RunTerminalEnvelope,
    TerminalCallbackHandler,
    TerminalCallbackRegistry,
)

logger = logging.getLogger("lionagi.state.lifecycle.notify_settings")  # its name before the move

__all__ = (
    "MAX_CORRELATION_ID_CHARS",
    "NotifyConfigResolution",
    "NotifyProvenance",
    "DurableRunRecorder",
    "PayloadBuilder",
    "ResolvedNotifyHandler",
    "RunNotifyRecord",
    "NotifySettingsExplanation",
    "NotifySettingsSource",
    "build_handler",
    "check_correlation_id",
    "classify_notify_provenance",
    "explain_notify_settings",
    "record_notify_outcome_to_run",
    "record_notify_rejection_to_run",
    "register_run_notify_outcome_scope",
    "register_settings_terminal_callback",
    "resolve_notify_config",
    "resolve_durable_global_config",
    "unregister_run_notify_outcome_scope",
)

# quoted spans are stripped first so a literal pipe/&/$ inside quotes never
# reads as shell syntax -- only bare, unquoted metacharacters trip it.
_QUOTED_SPAN_RE = re.compile(r"'[^']*'|\"[^\"]*\"")
_SHELL_FEATURE_RE = re.compile(r"\|\||&&|[|<>;&`]|\$\(|\$\{|\$[A-Za-z_]")


def _looks_like_shell(command: str) -> bool:
    unquoted = _QUOTED_SPAN_RE.sub("", command)
    return bool(_SHELL_FEATURE_RE.search(unquoted))


# Placeholders that would put text from outside the notify config into argv, with
# the environment variable that carries the same value. The payload holds the run's
# cwd, save directory and playbook name. The invocation id is whatever `li agent
# --invocation` or LIONAGI_INVOCATION_ID was given: that path never checks it
# against the recorded invocations. Any argument, a whole one included, may be
# interpreted by the program the template names (`sh -c {payload}`), so neither is
# accepted anywhere in argv. The JSON on stdin carries both values as well.
# {status} stays: its value is one of the runtime's terminal statuses.
_CALLER_TEXT_PLACEHOLDERS = (
    ("{payload}", "LIONAGI_NOTIFY_PAYLOAD"),
    ("{invocation_id}", "LIONAGI_NOTIFY_INVOCATION_ID"),
)


def _caller_text_placeholder(argv: Sequence[str]) -> tuple[str, str, str] | None:
    """Return ``(token, placeholder, env var)`` for the first token that uses a
    placeholder carrying text from outside the config, or None."""
    for token in argv:
        for placeholder, env_var in _CALLER_TEXT_PLACEHOLDERS:
            if placeholder in token:
                return token, placeholder, env_var
    return None


def _reject_caller_text_placeholder(
    found: tuple[str, str, str], reporter: _ResolutionReporter
) -> NotifyConfigResolution:
    token, placeholder, env_var = found
    return reporter.reject(
        "on_terminal_placeholder_in_argv",
        "argv token %r uses %s, which is refused anywhere in argv because its value "
        "comes from outside the notify config and the program the template names "
        "may interpret its arguments. Read it from the JSON on stdin or from %s "
        "instead. Resolving to disabled.",
        token,
        placeholder,
        env_var,
    )


@dataclass(frozen=True)
class ResolvedNotifyHandler:
    """A validated, launchable adapter -- exactly one of argv/python_ref is set."""

    argv: tuple[str, ...] | None = None
    python_ref: str | None = None
    filter_kinds: tuple[str, ...] | None = None
    filter_ids: tuple[str, ...] | None = None


@dataclass(frozen=True)
class NotifyConfigResolution:
    """The outcome of resolving ``notify.on_terminal``: a handler, or why not.

    ``reason`` is set iff a notifier was asked for and rejected -- chosen
    silence (nothing configured, or explicitly off) carries no reason, so a
    misconfigured notifier stays distinguishable from an absent one. Reasons
    are short stable identifiers suitable for persistence. Legacy diagnostics
    may describe the offending value. Durable diagnostics carry scope and reason.
    """

    handler: ResolvedNotifyHandler | None = None
    reason: str | None = None


@dataclass(frozen=True)
class NotifyProvenance:
    """Separately resolved global, project-owned and explicit run settings.

    ``project_error`` is a diagnostic about the raw layer; it does not by
    itself declare a subscription or change the independent global outcome.
    """

    global_config: NotifyConfigResolution
    project_declared: bool
    project_config: NotifyConfigResolution
    project_error: str | None
    run_declared: bool
    run_config: NotifyConfigResolution


class DurableRunRecorder(Protocol):
    """A run-bound, serialized sink for independent notification outcomes."""

    def record(
        self,
        subscription: Literal["run", "global"],
        *,
        ok: bool,
        exit_code: int | None,
        stderr_text: str | None,
        reason: str | None,
    ) -> str | None: ...


# Nothing was configured, so there is nothing to report -- silence by choice.
_NOT_CONFIGURED = NotifyConfigResolution()


def _rejected(reason: str) -> NotifyConfigResolution:
    """A notifier was configured and this resolution refused it."""
    return NotifyConfigResolution(reason=reason)


class _ResolutionReporter(Protocol):
    def reject(self, reason: str, diagnostic: str, /, *args: Any) -> NotifyConfigResolution: ...


@dataclass(frozen=True)
class _LegacyResolutionReporter:
    scope: str
    filter_files: dict[Any, Path] | None = None

    def reject(self, reason: str, diagnostic: str, /, *args: Any) -> NotifyConfigResolution:
        if reason == "filter_has_unknown_keys" and self.filter_files:
            from lionagi.version import __version__

            fields = tuple(
                f"notify.on_terminal.filter.{key} in {self.filter_files[key]}" for key in args[0]
            )
            diagnostic += " Running lionagi %s."
            args = (fields, __version__)
        logger.warning("notify.on_terminal (%s) " + diagnostic, self.scope, *args)
        return _rejected(reason)


@dataclass(frozen=True)
class _DurableResolutionReporter:
    scope: str

    def warn_rejection(self, reason: str) -> None:
        logger.warning("notify.on_terminal %s configuration rejected: %s", self.scope, reason)

    def reject(self, reason: str, _diagnostic: str = "", /, *_args: Any) -> NotifyConfigResolution:
        self.warn_rejection(reason)
        return _rejected(reason)


def _reject_empty_argv(reporter: _ResolutionReporter) -> NotifyConfigResolution:
    return reporter.reject(
        "on_terminal_command_is_empty",
        "resolved to an empty command; use the "
        "argv-list mapping form ({adapter: {kind: exec, argv: [...]}}) to "
        "configure a real command. Resolving to disabled.",
    )


def _raw_terminal_layer(settings: Any) -> tuple[Any, str | None]:
    if not isinstance(settings, dict):
        return None, "settings_root_not_mapping"
    if "notify" not in settings:
        return None, None
    notify = settings["notify"]
    if not isinstance(notify, dict):
        return None, "notify_not_mapping"
    return notify.get("on_terminal"), None


def _filter_files(layers: list[tuple[Path, Any]]) -> dict[Any, Path]:
    """Remember field declarations before merging nested mappings in place.

    The last declaration wins even for an empty list or mapping, where
    there are no value sources to inspect.
    """
    files = {}
    for path, layer in layers:
        terminal, _ = _raw_terminal_layer(layer)
        filters = terminal.get("filter") if isinstance(terminal, dict) else None
        if isinstance(filters, Mapping):
            files.update(dict.fromkeys(filters, path))
    return files


def _resolve_durable_config(settings: Any, *, scope: str) -> NotifyConfigResolution:
    reporter = _DurableResolutionReporter(scope)
    source, reason = _raw_terminal_layer(settings)
    if reason is not None:
        return reporter.reject(reason)
    if source is None:
        return _NOT_CONFIGURED
    if isinstance(source, dict):
        enabled = source.get("enabled", True)
        if type(enabled) is not bool:
            return reporter.reject("enabled_not_boolean")
        if not enabled:
            return _NOT_CONFIGURED
        if not isinstance(source.get("adapter"), dict):
            return reporter.reject("enabled_without_adapter")
    return _resolve_shape(source, reporter=reporter)


def resolve_durable_global_config(settings: Any) -> NotifyConfigResolution:
    """Resolve one raw global layer; malformed settings are not chosen silence."""
    return _resolve_durable_config(settings, scope="global")


def classify_notify_provenance(
    global_settings: Any,
    project_settings: Any,
    *,
    override: str | dict[str, Any] | None = None,
) -> NotifyProvenance:
    """Classify layers independently without changing legacy merged resolution."""
    global_config = resolve_durable_global_config(global_settings)
    project_source, project_reason = _raw_terminal_layer(project_settings)
    declared = isinstance(project_source, str)
    if isinstance(project_source, dict):
        declared = "adapter" in project_source
        if "enabled" in project_source and type(project_source["enabled"]) is not bool:
            project_reason = "enabled_not_boolean"
    elif project_source is not None and not isinstance(project_source, str):
        project_reason = "on_terminal_not_string_or_mapping"
    if declared and project_reason is not None:
        project_config = _DurableResolutionReporter("project").reject(project_reason)
    elif declared:
        project_config = _resolve_durable_config(
            {"notify": {"on_terminal": project_source}}, scope="project"
        )
    else:
        project_config = _NOT_CONFIGURED
        if project_reason is not None:
            _DurableResolutionReporter("project").warn_rejection(project_reason)
    run_declared = override is not None
    run_reporter = _DurableResolutionReporter("override")
    if isinstance(override, dict) and type(override.get("enabled", True)) is not bool:
        run_config = run_reporter.reject("enabled_not_boolean")
    else:
        run_config = (
            _resolve_shape(override, reporter=run_reporter) if run_declared else _NOT_CONFIGURED
        )
    return NotifyProvenance(
        global_config=global_config,
        project_declared=declared,
        project_config=project_config,
        project_error=project_reason,
        run_declared=run_declared,
        run_config=run_config,
    )


@dataclass(frozen=True)
class NotifySettingsSource:
    """One part of the effective ``notify.on_terminal`` and the file that supplied it.

    *part* is relative to ``notify.on_terminal``: ``on_terminal`` for a value with no
    parts (a string), otherwise a dotted path such as ``adapter.kind``, with list
    elements indexed (``adapter.argv[0]``) because the merge concatenates lists.
    """

    part: str
    file: str


@dataclass(frozen=True)
class NotifySettingsExplanation:
    """Where the effective ``notify.on_terminal`` comes from, read without running it."""

    global_file: str
    global_file_exists: bool
    project_file: str | None
    project_file_resolved: str | None
    search_root: str | None
    inside_search_root: bool | None
    on_terminal: Any
    sources: tuple[NotifySettingsSource, ...]
    resolution: NotifyConfigResolution | None
    durable: NotifyProvenance | None
    notes: tuple[str, ...]
    error: str | None = None


_PER_RUN_NOTE = (
    "a per-run --notify, or a notifier a program registers for one run, replaces this "
    "value for that run"
)
_MCP_COMMAND_NOTE = (
    "LIONAGI_MCP_NOTIFY_COMMAND is set and replaces the settings adapter for runs the MCP "
    "server starts"
)
_UNBOUNDED_NOTE = (
    "LIONAGI_PROJECT_SEARCH_ROOT is /, so the project-settings search is unbounded: any "
    "parent directory's .lionagi/settings.yaml can supply this value"
)


def _default_bound_note(last: Path) -> str:
    return (
        "LIONAGI_PROJECT_SEARCH_ROOT is unset or empty, so the project-settings search stops "
        f"at {last}: the nearest directory holding .git, else the account home, else the "
        "run's own directory"
    )


def _flatten_sources(sources: Any, prefix: str = "") -> list[NotifySettingsSource]:
    if isinstance(sources, dict):
        found: list[NotifySettingsSource] = []
        for key, item in sources.items():
            found += _flatten_sources(item, f"{prefix}.{key}" if prefix else str(key))
        return found
    if isinstance(sources, list):
        return [
            NotifySettingsSource(part=f"{prefix or 'on_terminal'}[{index}]", file=file)
            for index, file in enumerate(sources)
        ]
    return [NotifySettingsSource(part=prefix or "on_terminal", file=sources)]


def explain_notify_settings(project_dir: str | Path | None = None) -> NotifySettingsExplanation:
    """Name the files that supply the effective ``notify.on_terminal``, part by part.

    Reads the settings layers through the search every run uses, and merges them with the
    one merge :func:`lionagi.settings.load_settings` calls, which returns each part of the
    value with the file it came from; nothing here works the files out a second time. The
    result is resolved as :func:`resolve_notify_config` resolves it. Starts no process. A
    layer that cannot be read, or a search root that cannot be applied, is reported in
    ``error`` rather than raised.
    """
    import copy

    from lionagi.settings import project_search_dirs, project_search_root, user_settings_path

    notes = [_PER_RUN_NOTE]
    if os.environ.get("LIONAGI_MCP_NOTIFY_COMMAND"):
        notes.append(_MCP_COMMAND_NOTE)
    global_file = user_settings_path(check=False)
    base = {
        "global_file": str(global_file),
        "global_file_exists": os.path.lexists(global_file),
        "notes": tuple(notes),
    }
    try:
        search_root = project_search_root()
        layers = settings_layers(project_dir, include_project=True)
        searched = project_search_dirs(project_dir)
    except Exception as exc:  # noqa: BLE001
        # Reported, not raised: the read names what it could not read.
        return NotifySettingsExplanation(
            **base,
            project_file=None,
            project_file_resolved=None,
            search_root=None,
            inside_search_root=None,
            on_terminal=None,
            sources=(),
            resolution=None,
            durable=None,
            error=f"{type(exc).__name__}: {exc}",
        )
    if search_root is None:
        inside = None
        base["notes"] = (*base["notes"], _default_bound_note(searched[-1]))
    else:
        # The walk examines nothing when the run's directory is outside the root.
        inside = bool(searched)
        if search_root == Path(search_root.anchor):
            base["notes"] = (*base["notes"], _UNBOUNDED_NOTE)

    # The raw layers as read, for the durable classification: the merge below takes
    # mappings from the layers and merges into them.
    raw_layers = copy.deepcopy([layer for _path, layer in layers])
    files = _filter_files(layers)
    merged, sources = merge_settings_layers(layers)
    notify = merged.get("notify")
    on_terminal = notify.get("on_terminal") if isinstance(notify, dict) else None
    notify_sources = sources.get("notify")
    terminal_sources = (
        notify_sources.get("on_terminal")
        if isinstance(notify_sources, dict) and on_terminal is not None
        else None
    )
    project_file = layers[1][0] if len(layers) > 1 else None
    resolved = None
    if project_file is not None:
        # Named only when the file, or its .lionagi directory, is a link. A link above the
        # project's directory (macOS's /tmp, say) moves the whole path and is not the
        # file's own, so the comparison resolves that part on both sides.
        settings_dir = os.path.dirname(project_file)
        unlinked = os.path.join(
            os.path.realpath(os.path.dirname(settings_dir)),
            os.path.basename(settings_dir),
            os.path.basename(project_file),
        )
        if os.path.realpath(project_file) != unlinked:
            resolved = os.path.realpath(project_file)
    return NotifySettingsExplanation(
        **base,
        project_file=str(project_file) if project_file is not None else None,
        project_file_resolved=resolved,
        search_root=str(search_root) if search_root is not None else None,
        inside_search_root=inside,
        on_terminal=on_terminal,
        sources=tuple(_flatten_sources(terminal_sources)) if terminal_sources is not None else (),
        resolution=_resolve_settings(merged, files),
        durable=classify_notify_provenance(
            raw_layers[0], raw_layers[1] if len(raw_layers) > 1 else {}
        ),
    )


def resolve_notify_config(
    *,
    settings: dict[str, Any] | None = None,
    override: str | dict[str, Any] | None = None,
    project_dir: str | None = None,
) -> NotifyConfigResolution:
    """Resolve ``notify.on_terminal`` to a handler spec, or to why there is none.
    *override* wins outright when supplied; otherwise settings are loaded
    once (snapshot semantics) via the project-then-global merge.

    Always returns a :class:`NotifyConfigResolution`; see it for how a rejected
    notifier is distinguished from an unconfigured one.
    """
    if override is not None:
        return _resolve_shape(override, reporter=_LegacyResolutionReporter("override"))

    files = None
    if settings is None:
        try:
            layers = settings_layers(project_dir, include_project=True)
            files = _filter_files(layers)
            settings, _ = merge_settings_layers(layers)
        except Exception as exc:  # noqa: BLE001 -- malformed settings must never affect the run
            from lionagi._lionagi_dir_trust import UntrustedLionagiDirError

            if isinstance(exc, UntrustedLionagiDirError):
                # Not malformed: a gated run refuses an untrusted project directory
                # rather than carrying on without its settings (ADR-0088 Amendment 2).
                raise
            logger.warning("notify.on_terminal settings resolution failed: %s", exc)
            return _rejected("settings_load_failed")
    return _resolve_settings(settings, files)


def _resolve_settings(settings: Any, files: dict[Any, Path] | None) -> NotifyConfigResolution:
    source, _ = _raw_terminal_layer(settings)
    if source is None:
        return _NOT_CONFIGURED
    return _resolve_shape(source, reporter=_LegacyResolutionReporter("settings", files))


def _resolve_shape(source: Any, *, reporter: _ResolutionReporter) -> NotifyConfigResolution:
    if isinstance(source, str):
        return _resolve_string(source, reporter=reporter)
    if isinstance(source, dict):
        return _resolve_mapping(source, reporter=reporter)
    return reporter.reject(
        "on_terminal_not_string_or_mapping",
        "must be a string or mapping, got %s: %r",
        type(source).__name__,
        source,
    )


def _resolve_string(command: str, *, reporter: _ResolutionReporter) -> NotifyConfigResolution:
    if not command.strip():
        return _reject_empty_argv(reporter)
    if _looks_like_shell(command):
        return reporter.reject(
            "on_terminal_command_requires_shell_features",
            "value %r requires shell features (pipes, "
            "redirection, conjunction, or variable expansion) that are never "
            "honored -- no configuration shape reaches a shell. Use the "
            "argv-list mapping form instead. Resolving to disabled.",
            command,
        )
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return reporter.reject(
            "on_terminal_command_not_parseable",
            "value %r failed to parse as an argv "
            "command (%s); use the argv-list mapping form instead. "
            "Resolving to disabled.",
            command,
            exc,
        )
    if not argv:
        return _reject_empty_argv(reporter)
    found = _caller_text_placeholder(argv)
    if found is not None:
        return _reject_caller_text_placeholder(found, reporter)
    return NotifyConfigResolution(handler=ResolvedNotifyHandler(argv=tuple(argv)))


def _resolve_mapping(
    cfg: dict[str, Any], *, reporter: _ResolutionReporter
) -> NotifyConfigResolution:
    if cfg.get("enabled") is False:
        # Notification was configured off. Nothing was rejected, so this is the
        # chosen silence, not a failure to report back to the operator.
        return _NOT_CONFIGURED

    filter_kinds: tuple[str, ...] | None = None
    filter_ids: tuple[str, ...] | None = None
    if "filter" in cfg:
        filt = cfg["filter"]
        if not isinstance(filt, Mapping) or not filt:
            return reporter.reject(
                "filter_not_a_mapping",
                "filter must be a non-empty mapping, got %r; resolving to disabled.",
                filt,
            )

        unknown_keys = tuple(key for key in filt if key not in {"kinds", "ids"})
        if unknown_keys:
            return reporter.reject(
                "filter_has_unknown_keys",
                "filter keys must be 'kinds' and/or "
                "'ids', got unknown keys %r; resolving to disabled.",
                unknown_keys,
            )

        if "kinds" in filt:
            kinds = filt["kinds"]
            if (
                not isinstance(kinds, list)
                or not kinds
                or not all(isinstance(kind, str) for kind in kinds)
            ):
                return reporter.reject(
                    "filter_kinds_not_a_list_of_strings",
                    "filter.kinds must be a list of "
                    "strings with at least one value, got %r; resolving to disabled.",
                    kinds,
                )
            unsupported_kinds = tuple(kind for kind in kinds if kind not in EXECUTION_ENTITY_KINDS)
            if unsupported_kinds:
                return reporter.reject(
                    "filter_kinds_unsupported",
                    "filter.kinds contains unsupported "
                    "terminal entity kinds %r; expected only %r; resolving to disabled.",
                    unsupported_kinds,
                    tuple(sorted(EXECUTION_ENTITY_KINDS)),
                )
            filter_kinds = tuple(kinds)

        if "ids" in filt:
            ids = filt["ids"]
            if (
                not isinstance(ids, list)
                or not ids
                or not all(isinstance(entity_id, str) and bool(entity_id) for entity_id in ids)
            ):
                return reporter.reject(
                    "filter_ids_not_a_list_of_strings",
                    "filter.ids must be a list of "
                    "strings with at least one value, got %r; resolving to disabled.",
                    ids,
                )
            filter_ids = tuple(ids)

    adapter = cfg.get("adapter")
    if not isinstance(adapter, dict):
        if cfg.get("enabled"):
            return reporter.reject(
                "enabled_without_adapter",
                "mapping form is enabled with no adapter configured; resolving to disabled.",
            )
        # A mapping that never asked to be enabled and names no adapter asked
        # for nothing; that is the chosen silence, not a rejected notifier.
        return _NOT_CONFIGURED

    kind = adapter.get("kind")
    if kind == "exec":
        argv = adapter.get("argv")
        if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
            return reporter.reject(
                "exec_adapter_argv_not_a_list_of_strings",
                "exec adapter requires an argv list of strings, got %r; resolving to disabled.",
                argv,
            )
        if not argv:
            return _reject_empty_argv(reporter)
        found = _caller_text_placeholder(argv)
        if found is not None:
            return _reject_caller_text_placeholder(found, reporter)
        return NotifyConfigResolution(
            handler=ResolvedNotifyHandler(
                argv=tuple(argv), filter_kinds=filter_kinds, filter_ids=filter_ids
            )
        )

    if kind == "python":
        ref = adapter.get("ref")
        if not isinstance(ref, str) or ":" not in ref:
            return reporter.reject(
                "python_adapter_ref_invalid",
                "python adapter requires a 'module:callable' ref, got %r; resolving to disabled.",
                ref,
            )
        return NotifyConfigResolution(
            handler=ResolvedNotifyHandler(
                python_ref=ref, filter_kinds=filter_kinds, filter_ids=filter_ids
            )
        )

    return reporter.reject(
        "adapter_kind_unsupported",
        "adapter kind must be 'exec' or 'python', got %r; resolving to disabled.",
        kind,
    )


class RunNotifyRecord(Protocol):
    """Where a run keeps its notify outcome; the CLI's run directory is one."""

    def write_notify_outcome(self, data: dict) -> None: ...

    def write_notify_stderr(self, text: str) -> Path: ...


# Returns the path the adapter's stderr was captured to, or None.
OutcomeFn = Callable[..., "str | None"]


def record_notify_outcome_to_run(
    run: RunNotifyRecord, *, ok: bool, exit_code: int | None, stderr_text: str | None
) -> str | None:
    """Best-effort: record the exec adapter's outcome into *run*'s own
    notify_outcome.json (a single file, replacement semantics, never merged
    with -- or written into -- run.json), and capture the adapter's stderr
    to an owner-readable file beside it. Returns that file's path, or None
    if there was no stderr to capture. Never raises: this must never affect
    the run itself.

    The stderr text itself is never placed in the outcome record. Adapter
    output is free text that can contain a credential from any source --
    an inherited environment variable, a file the adapter read -- so it
    cannot be scrubbed by matching against values we know. Keeping it in
    one owner-only file, referenced by path, is what bounds the exposure:
    the aggregated surfaces (this record, the log, the warning channel)
    carry the path instead of the content.
    """
    stderr_path: str | None = None
    try:
        if stderr_text:
            stderr_path = str(run.write_notify_stderr(stderr_text))
    except Exception:  # noqa: BLE001 -- outcome bookkeeping must never affect the run
        logger.debug("failed to capture notify.on_terminal adapter stderr")
    try:
        run.write_notify_outcome(
            {
                "ok": ok,
                "exit_code": exit_code,
                "stderr_path": stderr_path,
            }
        )
    except Exception:  # noqa: BLE001 -- outcome bookkeeping must never affect the run
        logger.debug("failed to record notify.on_terminal outcome")
    return stderr_path


def record_notify_rejection_to_run(run: RunNotifyRecord, reason: str) -> None:
    """Best-effort: record into *run*'s own notify_outcome.json that a notifier
    was configured for this run and refused, so the run says which of the two
    silences it is. A run with nothing configured writes no file at all; a run
    whose notifier could not be resolved or built writes an unsuccessful
    outcome carrying the stable reason. Without this, a caller waiting on a
    terminal notice that can never arrive sees exactly what a caller that never
    asked for one sees. Never raises.

    ``exit_code`` and ``stderr_path`` are null because nothing was launched:
    the adapter was refused before it could run.
    """
    try:
        run.write_notify_outcome(
            {"ok": False, "exit_code": None, "stderr_path": None, "reason": reason}
        )
    except Exception:  # noqa: BLE001 -- outcome bookkeeping must never affect the run
        logger.debug("failed to record notify.on_terminal rejection", exc_info=True)


def _warn_adapter_failure(msg: str) -> None:
    try:
        from lionhub.state.log_channels import warn

        warn(msg)
    except Exception:  # noqa: BLE001 -- surfacing the failure must never affect the run
        logger.debug("failed to emit notify.on_terminal warn-channel line", exc_info=True)


# Redaction contract for adapter argv/stderr: see docs/internals/runtime.md.
STDERR_SNIPPET_LIMIT = 200

MIN_REDACTABLE_ARG_LEN = 4


def _adapter_label(argv: Sequence[str]) -> str:
    """The adapter's display name for every surface: argv[0]'s basename
    only, never the full argv (which may carry secret args)."""
    if not argv:
        return "<adapter>"
    return os.path.basename(str(argv[0])) or str(argv[0])


def _redact_arg_values(text: str, argv: Sequence[str]) -> str:
    """Replace any adapter argument value that appears verbatim in *text*.
    Longest values first so a substring never leaves a partial value behind;
    not a general secret scanner, see docs/internals/runtime.md."""
    values = sorted(
        (str(arg) for arg in tuple(argv)[1:] if len(str(arg)) >= MIN_REDACTABLE_ARG_LEN),
        key=len,
        reverse=True,
    )
    for value in values:
        text = text.replace(value, "***")
    return text


def _first_line(text: str, argv: Sequence[str] = ()) -> str | None:
    """First line of *text* with adapter argument values replaced, bounded
    to STDERR_SNIPPET_LIMIT chars.

    Redaction runs before bounding so a value straddling the limit cannot
    leave a partial value in the truncated result.
    """
    stripped = text.strip()
    if not stripped:
        return None
    line = _redact_arg_values(stripped.splitlines()[0], argv)
    if len(line) > STDERR_SNIPPET_LIMIT:
        line = line[:STDERR_SNIPPET_LIMIT] + "…"
    return line


async def _await_proc_dead(
    proc: asyncio.subprocess.Process, grace: float = 2.0, *, safe_logging: bool = False
) -> None:
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
    except Exception:  # noqa: BLE001 -- best-effort reap, never let this raise
        if safe_logging:
            logger.debug("notify.on_terminal global adapter: exec_reap_unconfirmed")
        else:
            logger.debug(
                "timed out waiting for notify.on_terminal adapter process %s to exit",
                proc.pid,
                exc_info=True,
            )


PayloadBuilder = Callable[[RunTerminalEnvelope], dict[str, Any]]
ArgvBuilder = Callable[[tuple[str, ...], RunTerminalEnvelope], Sequence[str]]
EnvBuilder = Callable[[RunTerminalEnvelope], Mapping[str, str]]

# The longest correlation_id a caller may give. A longer one is refused where it
# enters, at the --correlation-id flag and at an MCP submit, so no record, argv,
# environment or notice ever holds one.
MAX_CORRELATION_ID_CHARS = 200

# Unicode categories a correlation_id may not hold: control (Cc), format (Cf) and
# surrogate (Cs) characters, and the line (Zl) and paragraph (Zp) separators. The value
# rides the run's argv and environment and comes back in every notice, where a control,
# format or separator character can end or split a line a reader parses. A lone
# surrogate, which is what a byte that is not UTF-8 becomes in a POSIX argument, has no
# UTF-8 form, so a notice or record written as UTF-8 cannot carry it.
_CORRELATION_ID_REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def check_correlation_id(value: object) -> str:
    """Return *value* when a run can carry it as its caller's correlation_id.

    Raises ``ValueError`` naming the rule when *value* is not a string, is empty,
    is longer than ``MAX_CORRELATION_ID_CHARS`` characters, or holds a control,
    format or surrogate character or a line or paragraph separator. A leading '-' is allowed:
    the value reaches a child's argv bound to its flag as one ``--correlation-id=``
    token. A caller with no value leaves the field out, and the notice then reads
    ``null``.
    """
    if not isinstance(value, str):
        raise ValueError(f"correlation_id must be a string, not {type(value).__name__}")
    if not value:
        raise ValueError("correlation_id must not be empty; leave it out to send null")
    if len(value) > MAX_CORRELATION_ID_CHARS:
        raise ValueError(
            f"correlation_id is {len(value)} characters; the limit is {MAX_CORRELATION_ID_CHARS}"
        )
    for ch in value:
        if unicodedata.category(ch) in _CORRELATION_ID_REFUSED_CATEGORIES:
            raise ValueError(
                f"correlation_id holds {ch!r}; it takes no control, format or surrogate "
                "character and no line or paragraph separator"
            )
    return value


@dataclass(frozen=True)
class TerminalNoticeContext:
    """Optional run facts supplied by the execution surface."""

    run_id: str | None = None
    label: str | None = None
    sender: str | None = None
    cwd: str | None = None
    output_dir: str | None = None
    correlation_id: str | None = None

    def payload(self, envelope: RunTerminalEnvelope) -> dict[str, Any]:
        output_dir = self.output_dir or next(
            (
                artifact["location"]
                for artifact in envelope.artifacts
                if artifact.get("kind") in {"run_dir", "artifact_root"}
                and isinstance(artifact.get("location"), str)
            ),
            None,
        )
        return build_terminal_notice_payload(
            run_id=self.run_id or envelope.correlation.run_id,
            status=envelope.terminal_status,
            reason_code=envelope.reason_code,
            label=self.label,
            sender=self.sender,
            cwd=self.cwd,
            output_dir=output_dir,
            correlation_id=self.correlation_id,
            extensions=envelope.to_dict(),
        )


def build_terminal_notice_payload(
    *,
    status: str,
    run_id: str | None = None,
    reason_code: str | None = None,
    label: str | None = None,
    sender: str | None = None,
    cwd: str | None = None,
    output_dir: str | None = None,
    correlation_id: str | None = None,
    extensions: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the common executable-notifier fields and retain existing extension fields.

    *correlation_id* is the caller's own value, given at submit, returned unchanged;
    it is ``None`` when the caller gave none.
    """
    payload = dict(extensions or {})
    payload.setdefault("schema_version", SCHEMA_VERSION)
    payload.update(
        run_id=run_id,
        status=status,
        reason_code=reason_code,
        label=label,
        sender=sender,
        cwd=cwd,
        output_dir=output_dir,
        correlation_id=correlation_id,
    )
    return payload


_notice_scope: ContextVar[tuple[str, str, TerminalNoticeContext] | None] = ContextVar(
    "terminal_notice_scope", default=None
)


@contextmanager
def bind_terminal_notice_context(
    entity_kind: str, entity_id: str, context: TerminalNoticeContext
) -> Iterator[None]:
    """Supply exec payload context for one entity without changing handler selection."""
    token = _notice_scope.set((entity_kind, entity_id, context))
    try:
        yield
    finally:
        _notice_scope.reset(token)


def _default_payload(envelope: RunTerminalEnvelope) -> dict[str, Any]:
    scope = _notice_scope.get()
    if scope is not None and (envelope.entity.kind, envelope.entity.id) == scope[:2]:
        return scope[2].payload(envelope)
    return TerminalNoticeContext().payload(envelope)


def _noop_outcome_fn(*, ok: bool, exit_code: int | None, stderr_text: str | None) -> str | None:
    """No run is bound to this handler -- outcome recording is skipped
    rather than guessing at a target (see register_run_notify_outcome_scope).
    With no run directory there is nowhere owner-only to put the adapter's
    stderr, so it is dropped rather than routed to a shared surface."""
    return None


# The event loop keeps only weak references to its scheduled tasks.
_pending_exec_spawns: set[asyncio.Task[tuple[asyncio.subprocess.Process, float | None]]] = set()


def _make_exec_handler(
    argv: Sequence[str],
    *,
    payload_fn: PayloadBuilder = _default_payload,
    argv_fn: ArgvBuilder | None = None,
    env_fn: EnvBuilder | None = None,
    outcome_fn: OutcomeFn = _noop_outcome_fn,
    safe_logging: bool = False,
    on_timeout: Callable[[], None] | None = None,
    on_exec_failure: Callable[[str], None] | None = None,
) -> TerminalCallbackHandler:
    """Build an exec adapter whose late spawn cleanup requires a running loop, as in
    ``communicate_in_process_group``.
    """
    static_argv = tuple(argv)

    async def _exec_handler(envelope: RunTerminalEnvelope) -> None:
        payload = json.dumps(payload_fn(envelope)).encode()
        launch_argv = tuple(argv_fn(static_argv, envelope)) if argv_fn is not None else static_argv
        base_env = env_without_state_db_url()
        if env_fn is not None:
            base_env.update(env_fn(envelope))
        env, group_marker = prepare_process_group_env(base_env)
        proc = None
        leader_created = None
        primary: BaseException | None = None
        stderr_bytes = b""
        try:
            spawn = asyncio.create_task(_spawn_in_group(launch_argv, env, group_marker))
            _pending_exec_spawns.add(spawn)
            spawn.add_done_callback(_pending_exec_spawns.discard)
            try:
                proc, leader_created = await shield_quietly(spawn)
            except get_cancelled_exc_class():
                spawn.add_done_callback(partial(_end_abandoned_spawn, group_marker))
                raise
            _, stderr_bytes = await asyncio.wait_for(
                proc.communicate(payload), timeout=HANDLER_BUDGET_SECONDS
            )
        except BaseException as exc:
            primary = exc

        # Cleanup runs outside the exception handler: a new cancellation is not
        # hidden in the context of the timeout or cancellation being handled.
        if primary is not None and proc is not None:
            with CancelScope(shield=True):
                try:
                    group_witnesses = (
                        capture_group_witnesses(
                            proc,
                            expected_leader_created=leader_created,
                            expected_marker=group_marker,
                        )
                        if leader_created is not None
                        else ()
                    )
                except Exception:  # noqa: BLE001 -- fail closed for group signalling
                    group_witnesses = ()
                    logger.warning("notify.on_terminal global adapter: exec_cleanup_unconfirmed")
                try:
                    await aterminate_process_group(
                        proc, grace=None, group_witnesses=group_witnesses
                    )
                except Exception:  # noqa: BLE001 -- still attempt to reap the child
                    logger.warning("notify.on_terminal global adapter: exec_cleanup_unconfirmed")
                await _await_proc_dead(proc, safe_logging=safe_logging)
        if proc is not None:
            # The group has been read and, where the exchange failed, ended; the launcher's
            # sentinel leaves it once its lifeline is closed.
            _close_group_launch(proc)
        if isinstance(primary, (asyncio.TimeoutError, get_cancelled_exc_class())):
            if isinstance(primary, get_cancelled_exc_class()):
                raise primary
            if safe_logging:
                logger.warning("notify.on_terminal global adapter: exec_adapter_timeout")
            else:
                logger.warning(
                    "notify.on_terminal exec adapter %s timed out", _adapter_label(launch_argv)
                )
            if on_timeout is not None:
                on_timeout()
            else:
                outcome_fn(ok=False, exit_code=None, stderr_text=None)
            if not safe_logging:
                _warn_adapter_failure(
                    f"notify.on_terminal adapter {_adapter_label(launch_argv)} timed out"
                )
            return
        if primary is not None:
            if not isinstance(primary, Exception):
                raise primary
            reason = (
                "exec_adapter_post_spawn_failed"
                if proc is not None
                else "exec_adapter_launch_failed"
            )
            if safe_logging:
                logger.warning("notify.on_terminal global adapter: %s", reason)
            else:
                logger.warning(
                    "notify.on_terminal exec adapter %s failed to run: %s",
                    _adapter_label(launch_argv),
                    _first_line(str(primary), launch_argv),
                )
            if on_exec_failure is not None:
                on_exec_failure(reason)
            else:
                outcome_fn(ok=False, exit_code=None, stderr_text=None)
            if not safe_logging:
                detail = _first_line(str(primary), launch_argv)
                suffix = f": {detail}" if detail else ""
                _warn_adapter_failure(
                    f"notify.on_terminal adapter {_adapter_label(launch_argv)} failed to run{suffix}"
                )
            return
        assert proc is not None
        if proc.returncode != 0:
            stderr_text = stderr_bytes.decode(errors="replace").strip()
            stderr_path = outcome_fn(
                ok=False, exit_code=proc.returncode, stderr_text=stderr_text or None
            )
            if safe_logging:
                logger.warning("notify.on_terminal global adapter: exec_adapter_nonzero_exit")
            else:
                if stderr_text:
                    if stderr_path:
                        where = f"; stderr captured at {stderr_path}"
                    else:
                        where = "; stderr not captured (no run directory bound to this handler)"
                else:
                    where = ""
                logger.warning(
                    "notify.on_terminal exec adapter %s exited %s%s",
                    _adapter_label(launch_argv),
                    proc.returncode,
                    where,
                )
                _warn_adapter_failure(
                    f"notify.on_terminal adapter {_adapter_label(launch_argv)} exited "
                    f"{proc.returncode}{where}"
                )
        else:
            outcome_fn(ok=True, exit_code=0, stderr_text=None)

    return _exec_handler


def _make_python_handler(ref: str) -> TerminalCallbackHandler:
    module_path, _, func_name = ref.rpartition(":")
    module = import_module(module_path)
    return getattr(module, func_name)


def build_handler(
    resolved: ResolvedNotifyHandler,
    *,
    payload_fn: PayloadBuilder = _default_payload,
    argv_fn: ArgvBuilder | None = None,
    env_fn: EnvBuilder | None = None,
    outcome_fn: OutcomeFn | None = None,
    on_build_failure: Callable[[str], None] | None = None,
    safe_logging: bool = False,
    on_timeout: Callable[[], None] | None = None,
    on_exec_failure: Callable[[str], None] | None = None,
) -> TerminalCallbackHandler | None:
    """Build the process-local handler for a resolved adapter spec, or
    ``None`` if the spec fails to build (never raises). A python adapter ref
    is imported eagerly here so a bad ref resolves to disabled, not a crash.

    *outcome_fn*, if given, is called with the exec adapter's outcome
    (``ok``, ``exit_code``, ``stderr_text``) and returns the path its stderr
    was captured to, if any -- omit it (the default)
    when no specific run is bound to this handler; outcome recording is then
    skipped rather than guessing at a target run. Never applies to a python
    adapter (only the exec adapter's process outcome is tracked).

    *on_build_failure*, if given, is called with a stable reason when the spec
    is refused here. A spec that resolves and then fails to build is still a
    configured notifier that will never fire, and this is the only place that
    knows why; a caller that can record it (one bound to a run) passes this so
    the failure does not reduce to the same ``None`` as nothing configured.

    *on_exec_failure* receives a stable launch or post-spawn failure reason
    from the safe exec handler; without it, failures use *outcome_fn*.
    """
    if resolved.python_ref is not None:
        try:
            handler = _make_python_handler(resolved.python_ref)
        except Exception as exc:  # noqa: BLE001 -- a bad adapter ref must resolve to disabled
            if safe_logging:
                logger.warning("notify.on_terminal global adapter: python_adapter_unresolvable")
            else:
                logger.warning(
                    "notify.on_terminal python adapter %r failed to import: %s; resolving to disabled.",
                    resolved.python_ref,
                    exc,
                )
            # One identifier covers a missing module and a missing attribute:
            # the reason is the stable contract, and the warning above carries
            # which of the two it was.
            if on_build_failure is not None:
                on_build_failure("python_adapter_unresolvable")
            return None
        if not callable(handler):
            if safe_logging:
                logger.warning("notify.on_terminal global adapter: python_adapter_not_callable")
            else:
                logger.warning(
                    "notify.on_terminal python adapter %r resolved to a non-callable "
                    "%s; resolving to disabled.",
                    resolved.python_ref,
                    type(handler).__name__,
                )
            if on_build_failure is not None:
                on_build_failure("python_adapter_not_callable")
            return None
        return handler
    assert resolved.argv is not None  # _resolve_* never returns an empty spec
    kwargs: dict[str, Any] = {"payload_fn": payload_fn, "argv_fn": argv_fn, "env_fn": env_fn}
    if outcome_fn is not None:
        kwargs["outcome_fn"] = outcome_fn
    if safe_logging:
        kwargs["safe_logging"] = True
    if on_timeout is not None:
        kwargs["on_timeout"] = on_timeout
    if on_exec_failure is not None:
        kwargs["on_exec_failure"] = on_exec_failure
    return _make_exec_handler(resolved.argv, **kwargs)


def register_settings_terminal_callback(
    registry: TerminalCallbackRegistry = DEFAULT_TERMINAL_CALLBACKS,
    *,
    name: str = "notify.settings.on_terminal",
    project_dir: str | None = None,
) -> bool:
    """Resolve ``notify.on_terminal`` from settings once and register it (the
    CLI entry point and Studio service startup each call this once per
    process). Returns ``True`` iff a handler was installed; a rejected
    configuration is already reported through the resolver's own warning."""
    resolved = resolve_notify_config(project_dir=project_dir).handler
    if resolved is None:
        registry.unregister(name)
        return False
    handler = build_handler(resolved)
    if handler is None:
        registry.unregister(name)
        return False
    registry.register(
        name,
        handler,
        kinds=resolved.filter_kinds,
        ids=resolved.filter_ids,
    )
    return True


def register_run_notify_outcome_scope(
    run: RunNotifyRecord,
    *,
    entity_kind: str,
    entity_id: str,
    registry: TerminalCallbackRegistry = DEFAULT_TERMINAL_CALLBACKS,
    project_dir: str | None = None,
    notice_context: TerminalNoticeContext | None = None,
    on_resolved: Callable[[ResolvedNotifyHandler], None] | None = None,
) -> str | None:
    """Bind a settings notifier to one terminal entity and record the outcome on *run*.

    The scoped registration takes over dispatch for that entity from the
    process-wide default.
    Returns the registration name (pass to
    ``unregister_run_notify_outcome_scope`` in a ``finally`` block), or
    ``None`` if disabled or filtered out (never raises); a notifier this run
    asked for and could not have is recorded onto the run before returning --
    see docs/internals/runtime.md for the silence-vs-rejection contract. *on_resolved*, if
    given, is called with the resolved spec once the notifier is registered, so the run can
    send its other notices through the same adapter."""
    resolution = resolve_notify_config(project_dir=project_dir)
    if resolution.reason is not None:
        record_notify_rejection_to_run(run, resolution.reason)
        return None
    resolved = resolution.handler
    if resolved is None:
        return None
    # override dispatches on its own match, so it must re-apply the configured
    # filter itself rather than deferring to the process-wide registration's
    if resolved.filter_kinds is not None and entity_kind not in resolved.filter_kinds:
        return None
    if resolved.filter_ids is not None and entity_id not in resolved.filter_ids:
        return None

    def _outcome_fn(*, ok: bool, exit_code: int | None, stderr_text: str | None) -> str | None:
        return record_notify_outcome_to_run(
            run, ok=ok, exit_code=exit_code, stderr_text=stderr_text
        )

    def _build_failure(reason: str) -> None:
        record_notify_rejection_to_run(run, reason)

    handler = build_handler(
        resolved,
        payload_fn=notice_context.payload if notice_context is not None else _default_payload,
        outcome_fn=_outcome_fn,
        on_build_failure=_build_failure,
    )
    if handler is None:
        return None
    name = f"notify.settings.on_terminal.{entity_kind}.{entity_id}"
    registry.register(name, handler, kinds=[entity_kind], ids=[entity_id], override=True)
    if on_resolved is not None:
        on_resolved(resolved)
    return name


def unregister_run_notify_outcome_scope(
    name: str | None,
    registry: TerminalCallbackRegistry = DEFAULT_TERMINAL_CALLBACKS,
) -> None:
    if name is not None:
        registry.unregister(name)
