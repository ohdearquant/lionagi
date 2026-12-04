# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Load and merge agent settings from global + project-local .lionagi/settings.yaml."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from lionagi._errors import ConfigurationError
from lionagi.ln._proc import communicate_in_process_group

__all__ = (
    "apply_hooks_from_settings",
    "load_settings",
    "parse_external_hooks",
)

from lionagi._settings import _deep_merge as _deep_merge
from lionagi._settings import load_settings

from .spec import AgentSpec

logger = logging.getLogger("lionagi.agent.settings")

_DEFAULT_TRUSTED_HOOK_MODULES: frozenset[str] = frozenset({"lionhub.agent.hooks"})


def apply_hooks_from_settings(
    config: AgentSpec,
    settings: dict[str, Any] | None = None,
    *,
    trusted_hook_modules: set[str] | frozenset[str] | None = None,
) -> AgentSpec:
    """Resolve hook specs from settings and register them on the AgentSpec; returns config.

    Handles two independent blocks: legacy ``hooks:`` (in-process callables,
    attached to ``config.hook_handlers`` here) and ``hooks_external:``
    (external commands, attached to ``config.external_hooks`` for
    ``create_agent`` to wire once a ``Branch`` exists). Unrelated to the
    same-named field on a plugin manifest, which is inert data only.
    """
    if settings is None:
        settings = load_settings()

    if trusted_hook_modules is None:
        trusted_hook_modules = _DEFAULT_TRUSTED_HOOK_MODULES

    hooks_config = settings.get("hooks", {})

    pending = []
    for phase, register in (
        ("pre", config.pre),
        ("post", config.post),
        ("on_error", config.on_error),
    ):
        for tool_name, hook_specs in hooks_config.get(phase, {}).items():
            if not isinstance(hook_specs, list):
                hook_specs = [hook_specs]
            for spec in hook_specs:
                handler = _resolve_hook_spec(spec, phase, tool_name, trusted_hook_modules)
                if handler is not None:
                    pending.append((register, tool_name, handler))

    # Validate both blocks before mutating the caller's spec. A repaired retry starts clean.
    external_config = settings.get("hooks_external")
    external = parse_external_hooks(external_config) if external_config else ()
    for register, tool_name, handler in pending:
        register(tool_name, handler)
    config.external_hooks.extend(external)
    return config


_DIRECTIONS = ("agent", "harness", "both")
_ON_FAILURE = ("allow", "block")


def parse_external_hooks(
    external_config: dict[str, Any], *, direction: str = "agent"
) -> list[dict[str, Any]]:
    """Parse + validate a ``hooks_external:`` block into flat entry dicts.

    Each returned entry is ``{event, matcher, command, timeout, source, direction,
    on_failure}``. *direction* is the reader: ``"agent"`` for lionagi's own runtime, which
    skips entries declaring ``direction: harness``, or ``"harness"`` for ``li hooks run``,
    which skips entries declaring ``direction: agent`` and accepts every event name.

    Raises ``ExternalHookConfigError`` (a ``ValueError`` subtype) at the first unmappable
    event, non-``command`` type, invalid argv, or invalid ``direction`` / ``on_failure``
    value -- config load fails loud rather than silently dropping a declared guard. For the
    agent reader an event lionagi has no seam for is unmappable unless its entry declares
    ``direction: harness``.
    """
    from lionhub.hooks.external import (
        SUPPORTED_EVENTS,
        ExternalHookConfigError,
        validate_argv,
    )

    if direction not in ("agent", "harness"):
        raise ValueError(f"direction must be 'agent' or 'harness', got {direction!r}")
    if not isinstance(external_config, dict):
        raise ExternalHookConfigError(
            f"hooks_external: must be a mapping of event -> matcher groups, got {external_config!r}"
        )

    entries: list[dict[str, Any]] = []
    for event, matcher_groups in external_config.items():
        if not isinstance(event, str) or not event:
            raise ExternalHookConfigError(
                f"hooks_external: event names must be non-empty strings, got {event!r}"
            )
        no_seam = (
            f"hooks_external: no seam for event {event!r}; LionAGI has no hook point for it. "
            f"Supported events: {sorted(SUPPORTED_EVENTS)}. An entry meant only for "
            "`li hooks run` declares direction: harness."
        )
        if not isinstance(matcher_groups, list):
            matcher_groups = [matcher_groups]
        if direction == "agent" and event not in SUPPORTED_EVENTS and not matcher_groups:
            raise ExternalHookConfigError(no_seam)
        for group in matcher_groups:
            if not isinstance(group, dict):
                raise ExternalHookConfigError(
                    f"hooks_external.{event}: entry must be a mapping, got {group!r}"
                )
            matcher = group.get("matcher")
            hook_specs = group.get("hooks", [])
            if not isinstance(hook_specs, list):
                hook_specs = [hook_specs]
            for spec in hook_specs:
                if not isinstance(spec, dict):
                    raise ExternalHookConfigError(
                        f"hooks_external.{event}: hook entry must be a mapping, got {spec!r}"
                    )
                hook_type = spec.get("type", "command")
                if hook_type != "command":
                    raise ExternalHookConfigError(
                        f"hooks_external.{event}: unsupported hook type {hook_type!r}; "
                        "only 'command' is implemented (reserved: http, mcp_tool, prompt)"
                    )
                entry_direction = spec.get("direction", "both")
                if entry_direction not in _DIRECTIONS:
                    raise ExternalHookConfigError(
                        f"hooks_external.{event}: direction must be one of "
                        f"{', '.join(_DIRECTIONS)}, got {entry_direction!r}"
                    )
                on_failure = spec.get("on_failure", "allow")
                if on_failure not in _ON_FAILURE:
                    raise ExternalHookConfigError(
                        f"hooks_external.{event}: on_failure must be allow or block, "
                        f"got {on_failure!r}"
                    )
                if direction == "agent":
                    if entry_direction == "harness":
                        continue
                    if event not in SUPPORTED_EVENTS:
                        raise ExternalHookConfigError(no_seam)
                elif entry_direction == "agent":
                    continue
                command = validate_argv(spec.get("command"))
                entries.append(
                    {
                        "event": event,
                        "matcher": matcher,
                        "command": command,
                        "timeout": float(spec.get("timeout", 60.0)),
                        "source": spec.get("source"),
                        "direction": entry_direction,
                        "on_failure": on_failure,
                    }
                )
    return entries


def _resolve_hook_spec(
    spec: Any,
    phase: str,
    tool_name: str,
    trusted_hook_modules: set[str] | frozenset[str],
) -> Callable | None:
    """Resolve a hook spec dict or import-path string to an async callable."""
    if isinstance(spec, dict) and "python" in spec:
        import_path = spec["python"]
    elif isinstance(spec, dict) and "command" in spec:
        return _make_shell_hook(spec["command"], phase, tool_name)
    else:
        import_path = spec
    if not isinstance(import_path, str):
        shape = (
            f"mapping with keys {list(spec)!r}" if isinstance(spec, dict) else type(spec).__name__
        )
        detail = (
            f"Unrecognized {phase} hook spec ({shape}) for tool {tool_name!r}. "
            "Expected a module:callable string or a mapping with a python path or command argv."
        )
        if phase == "pre":
            raise ConfigurationError(detail)
        logger.warning("%s Skipping observer.", detail)
        return None
    handler = _import_hook(import_path, trusted_hook_modules=trusted_hook_modules)
    if handler is None and phase == "pre":
        raise ConfigurationError(
            f"Configured pre-tool hook {import_path!r} for {tool_name!r} must resolve to a callable."
        )
    return handler


def _import_hook(
    import_path: str,
    *,
    trusted_hook_modules: set[str] | frozenset[str],
) -> Callable | None:
    """Import a hook function from 'module.path:function_name'.

    A missing target or non-callable attribute leaves the caller to apply its phase policy.
    Untrusted modules and exceptions from code executing during import propagate.
    """
    if not isinstance(import_path, str) or ":" not in import_path:
        logger.warning("Configured Python hook %r needs a module:callable path", import_path)
        return None
    module_path, _, func_name = import_path.rpartition(":")
    from lionagi import _moved, ln

    canonical_module = _moved.resolve(module_path) or module_path
    trusted_modules = {_moved.resolve(name) or name for name in trusted_hook_modules}
    if canonical_module not in trusted_modules:
        raise PermissionError(
            f"Untrusted hook module {module_path!r}. Add it to trusted_hook_modules to allow."
        )
    try:
        module = ln.import_module(module_path)
    except ModuleNotFoundError as exc:
        from traceback import walk_tb

        # A dotted target may be missing a parent package. An existing module or package
        # can itself raise a same-named import error while its body is executing.
        missing = exc.name
        target_missing = missing and any(
            name == missing or name.startswith(missing + ".")
            for name in (module_path, canonical_module)
        )
        if not target_missing or any(
            frame.f_code.co_name in ("<module>", "create_module", "exec_module")
            for frame, _ in walk_tb(exc.__traceback__)
        ):
            raise
        logger.warning("Could not import the module of configured hook %s: %s", import_path, exc)
        return None
    # Only the lookup is guarded here: an AttributeError raised while the module itself
    # executes is a fault in that module and propagates rather than reading as a missing name.
    try:
        handler = getattr(module, func_name)
    except AttributeError as exc:
        logger.warning("Configured hook %s names no attribute in its module: %s", import_path, exc)
        return None
    if not callable(handler):
        logger.warning("Configured hook %s does not name a callable", import_path)
        return None
    return handler


async def _run_hook(argv: list[str], payload: bytes) -> tuple[int | None, bytes]:
    """Run one hook command to completion and return its exit code and stderr.

    Whatever ends the exchange early (a timeout, a failed exchange, a cancelled tool
    call) kills the hook's whole process group before the exception leaves, so
    neither the hook nor anything it started keeps running with side effects after
    the hook is given up on.
    """
    returncode, _, stderr_bytes = await communicate_in_process_group(argv, payload, timeout=10)
    return returncode, stderr_bytes


def _make_shell_hook(command_template: list[str], phase: str, tool_name: str) -> Callable:
    """Create an async hook running an argv command; pre-hooks raise PermissionError on non-zero exit."""
    if not isinstance(command_template, list) or not all(
        isinstance(x, str) for x in command_template
    ):
        raise ValueError(
            f"Hook command must be an argv list (e.g. ['ruff', 'format', '{{file_path}}']), "
            f"not a shell string. Got: {command_template!r}"
        )

    def _render_argv(values: dict[str, Any]) -> list[str]:
        rendered = []
        for part in command_template:
            for key, value in values.items():
                part = part.replace(f"{{{key}}}", str(value))
            rendered.append(part)
        return rendered

    if phase == "pre":

        async def shell_pre_hook(tn: str, action: str, args: dict) -> dict | None:
            argv = _render_argv(args)
            # The payload is serialized before the child exists, so a value that
            # cannot be serialized refuses the call without leaving a child behind.
            try:
                payload = json.dumps(args).encode()
            except Exception as e:
                raise PermissionError(f"Hook execution error: {e}") from e
            try:
                returncode, stderr_bytes = await _run_hook(argv, payload)
            except TimeoutError as err:
                raise PermissionError(f"Hook timed out: {argv[0]!r}") from err
            except Exception as e:
                raise PermissionError(f"Hook execution error: {e}") from e
            if returncode != 0:
                msg = stderr_bytes.decode(errors="replace").strip() or f"Hook blocked: {argv[0]!r}"
                raise PermissionError(msg)
            return None

        return shell_pre_hook

    else:

        async def shell_post_hook(tn: str, action: str, args: dict, result: dict) -> dict | None:
            argv = _render_argv({**args, **result})
            # Serialized before the child exists, as in the pre-hook.
            try:
                payload = json.dumps(result).encode()
            except Exception as exc:
                logger.warning("hook subprocess error (swallowed)", exc_info=exc)
                return None
            try:
                await _run_hook(argv, payload)
            except TimeoutError as exc:
                logger.warning("hook subprocess timed out (swallowed)", exc_info=exc)
            except Exception as exc:
                logger.warning("hook subprocess error (swallowed)", exc_info=exc)
            return None

        return shell_post_hook
