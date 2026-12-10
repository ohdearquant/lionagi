# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Fill declared secrets into a spawned CLI child's environment.

See docs/internals/providers.md#declared-secret-lookup for the design
(``secrets.lookup`` in the global ``settings.yaml`` in ``LIONAGI_HOME``, never the
project-local one).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any, TypeVar

from lionagi.ln import (
    aterminate_process_group,
    capture_group_witnesses,
    prepare_process_group_env,
)
from lionagi.ln._proc import (
    _await_child_exit,
    _close_group_launch,
    _end_abandoned_spawn,
    _spawn_in_group,
    env_without_state_db_url,
)
from lionagi.ln.concurrency import CancelScope, get_cancelled_exc_class
from lionagi.ln.concurrency.errors import shield_quietly

__all__ = (
    "OneNameLookup",
    "ResolvedSecretLookup",
    "SecretLookupResolution",
    "fill_declared_secrets",
    "fill_declared_secrets_and_names",
    "lookup_one_name",
    "resolve_secret_lookup_config",
)

# The logger keeps the name it had before the module moved, so handlers and
# filters configured for that name still receive its records.
logger = logging.getLogger("lionagi.providers._secret_resolution")

# POSIX-portable environment variable name. The names are the one part of the
# configuration interpolated into an argument, so a name that is not one is
# refused rather than passed to the command.
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# The token in each argument replaced with the variable being looked up.
_NAME_PLACEHOLDER = "{name}"

# A lookup runs on the spawn path, so its budget is what a caller will accept
# waiting before the CLI child starts. A keychain that wants to prompt will
# exceed this, which is deliberate: the prompt is answered once, out of band,
# and the variable exported, rather than blocking every leg.
_LOOKUP_TIMEOUT_SECONDS = 15.0
_REAP_TIMEOUT_SECONDS = 2.0
# What a lookup command that has exited left running in its group gets SIGTERM, and
# SIGKILL once this has passed.
_LEFTOVER_GRACE_SECONDS = 1.0

_T = TypeVar("_T")

_ALLOWED_KEYS = frozenset({"argv", "names", "enabled"})


@dataclass(frozen=True)
class ResolvedSecretLookup:
    """A validated lookup: a fixed program, and the names it may be asked for."""

    argv: tuple[str, ...]
    names: tuple[str, ...]


@dataclass(frozen=True)
class SecretLookupResolution:
    """The outcome of resolving ``secrets.lookup``: a lookup, or why not.

    ``reason`` is set iff a lookup was asked for and refused (not for chosen
    silence — nothing configured, or ``enabled: false``), so a misconfigured
    lookup stays distinguishable from an absent one. Reasons are short stable
    identifiers; the offending value goes in the matching warning instead.
    """

    lookup: ResolvedSecretLookup | None = None
    reason: str | None = None


# Nothing was configured, so nothing was refused.
_NOT_CONFIGURED = SecretLookupResolution()


def _rejected(reason: str) -> SecretLookupResolution:
    return SecretLookupResolution(reason=reason)


def resolve_secret_lookup_config(
    *, settings: dict[str, Any] | None = None
) -> SecretLookupResolution:
    """Resolve ``secrets.lookup`` to a validated lookup, or to why there is none.

    Every refusal is total: one bad name rejects the whole block rather than
    being dropped from it, so a silently-skipped name can't read as configured
    while resolving nothing.
    """
    if settings is None:
        # Load settings only when the provider spawn path needs them. The core
        # reader avoids importing agent construction or hook wiring.
        from lionagi._settings import SettingsLocationError, load_settings

        try:
            settings = load_settings(include_project=False)
        except SettingsLocationError:
            # Not a malformed file: the settings exist elsewhere, and resolving no lookup would
            # run the spawn as if none were configured.
            raise
        except Exception as exc:  # noqa: BLE001 -- malformed settings must never block a spawn
            logger.warning("secrets.lookup settings resolution failed: %s", exc)
            return _rejected("settings_load_failed")

    secrets_cfg = settings.get("secrets") if isinstance(settings, dict) else None
    source = secrets_cfg.get("lookup") if isinstance(secrets_cfg, Mapping) else None
    if source is None:
        return _NOT_CONFIGURED

    if not isinstance(source, Mapping):
        logger.warning(
            "secrets.lookup must be a mapping with 'argv' and 'names', got %s",
            type(source).__name__,
        )
        return _rejected("lookup_not_a_mapping")

    if source.get("enabled") is False:
        return _NOT_CONFIGURED

    unknown = [str(i) for i, key in enumerate(source) if key not in _ALLOWED_KEYS]
    if unknown:
        # A value pasted where a key belongs is reported by its place, never echoed.
        logger.warning(
            "secrets.lookup keys must be 'argv', 'names' and/or 'enabled'; unknown keys "
            "at position %s; resolving to disabled.",
            ", ".join(unknown),
        )
        return _rejected("lookup_has_unknown_keys")

    argv = source.get("argv")
    if (
        not isinstance(argv, Sequence)
        or isinstance(argv, str)
        or not all(isinstance(arg, str) for arg in argv)
    ):
        problem = (
            " (a command string is not an argument list)"
            if isinstance(argv, str)
            else " (contains non-string entries)"
            if isinstance(argv, Sequence)
            else ""
        )
        logger.warning(
            "secrets.lookup argv must be a list of strings, got %s%s; resolving to disabled.",
            type(argv).__name__,
            problem,
        )
        return _rejected("lookup_argv_not_a_list_of_strings")
    if not argv:
        logger.warning("secrets.lookup argv is empty; resolving to disabled.")
        return _rejected("lookup_argv_is_empty")
    if not any(_NAME_PLACEHOLDER in arg for arg in argv[1:]):
        logger.warning(
            "secrets.lookup argv contains no %s placeholder, so it cannot say "
            "which secret it is being asked for; resolving to disabled.",
            _NAME_PLACEHOLDER,
        )
        return _rejected("lookup_argv_has_no_name_placeholder")
    if _NAME_PLACEHOLDER in argv[0]:
        logger.warning(
            "secrets.lookup argv[0] is the program to run and must not vary "
            "with the variable being looked up; resolving to disabled."
        )
        return _rejected("lookup_argv_program_is_not_fixed")

    names = source.get("names")
    if (
        not isinstance(names, Sequence)
        or isinstance(names, str)
        or not all(isinstance(name, str) for name in names)
    ):
        problem = (
            " (a single string is not a list)"
            if isinstance(names, str)
            else " (contains non-string entries)"
            if isinstance(names, Sequence)
            else ""
        )
        logger.warning(
            "secrets.lookup names must be a list of strings, got %s%s; resolving to disabled.",
            type(names).__name__,
            problem,
        )
        return _rejected("lookup_names_not_a_list_of_strings")
    if not names:
        logger.warning("secrets.lookup names is empty; resolving to disabled.")
        return _rejected("lookup_names_is_empty")
    invalid = [str(i) for i, name in enumerate(names) if not _ENV_NAME_RE.match(name)]
    if invalid:
        logger.warning(
            "secrets.lookup names must be environment variable names; invalid entries "
            "at index %s; resolving to disabled.",
            ", ".join(invalid),
        )
        return _rejected("lookup_names_has_an_invalid_environment_variable_name")

    return SecretLookupResolution(lookup=ResolvedSecretLookup(argv=tuple(argv), names=tuple(names)))


def _close_stdout_pipe(proc: asyncio.subprocess.Process) -> None:
    """Close just stdout when the event loop exposes its pipe transport."""
    try:
        transport = getattr(proc, "_transport", None)
        get_pipe = getattr(transport, "get_pipe_transport", None)
        pipe = get_pipe(1) if callable(get_pipe) else None
        close = getattr(pipe, "close", None)
        is_closing = getattr(pipe, "is_closing", None)
        if not callable(close) or (callable(is_closing) and is_closing()):
            logger.debug("secret lookup stdout pipe is unavailable or already closed")
            return
        close()
    except Exception:  # noqa: BLE001 -- transport details may contain command output
        logger.debug("secret lookup stdout pipe could not be closed")


async def _terminate_and_reap(
    proc: asyncio.subprocess.Process,
    leader_created: float | None,
    group_marker: str,
    *,
    ignore_drain_failure: bool,
) -> None:
    # The spawn marker lets a member that outlived the lookup, the launcher's sentinel among
    # them, prove the group is still this lookup's once the command itself has exited.
    group_witnesses = (
        capture_group_witnesses(
            proc, expected_leader_created=leader_created, expected_marker=group_marker
        )
        if leader_created is not None
        else ()
    )
    terminate_error: Exception | None = None
    try:
        await aterminate_process_group(proc, grace=None, group_witnesses=group_witnesses)
    except Exception as exc:  # noqa: BLE001 -- still reap the child, then re-raise below
        terminate_error = exc
    _close_group_launch(proc)

    async def drain() -> None:
        # Waiting for process exit can also wait for stdout to close. Discard
        # output concurrently so a full pipe cannot prevent the child reaping.
        try:
            if proc.stdout is not None:
                while await proc.stdout.read(65536):
                    pass
        except Exception:  # noqa: BLE001 -- the ordinary path did not read stdout before
            if not ignore_drain_failure:
                raise
            _close_stdout_pipe(proc)
            logger.debug("secret lookup stdout drain failed")

    tasks = {asyncio.create_task(drain()), asyncio.create_task(proc.wait())}
    timed_out = False
    cleanup_failed = False
    try:
        done, pending = await asyncio.wait(
            tasks, timeout=_REAP_TIMEOUT_SECONDS, return_when=asyncio.FIRST_EXCEPTION
        )
        # Preserve an existing cleanup failure while still finalizing the other task.
        for task in done:
            task.result()
        if terminate_error is not None:
            raise terminate_error
        timed_out = bool(pending)
    except BaseException:
        cleanup_failed = True
        raise
    finally:
        # Drop the local reference: the raised exception's traceback holds this frame.
        terminate_error = None
        pending = {task for task in tasks if not task.done()}
        for task in pending:
            task.cancel()
        if pending or cleanup_failed:
            _close_stdout_pipe(proc)
        await asyncio.gather(*tasks, return_exceptions=True)
    if timed_out:
        logger.warning("secret lookup cleanup exceeded its reap timeout")


async def _terminate(
    proc: asyncio.subprocess.Process, leader_created: float | None, group_marker: str
) -> None:
    await _terminate_and_reap(proc, leader_created, group_marker, ignore_drain_failure=True)


async def _await_cleanup(operation: Awaitable[None]) -> None:
    # Shield cleanup from both task cancellation and cancellation scopes, while
    # retaining a cancellation that arrives after cleanup has started.
    cleanup = asyncio.ensure_future(operation)
    try:
        await shield_quietly(cleanup)
    except asyncio.CancelledError:
        with CancelScope(shield=True):
            while not cleanup.done():
                try:
                    await shield_quietly(cleanup)
                except asyncio.CancelledError:
                    continue
                except Exception:  # noqa: BLE001 -- preserve the caller's cancellation
                    break
        # A cleanup failure must not replace the caller's cancellation. It is reported by type
        # only: the message can carry the lookup command's output.
        if not cleanup.cancelled() and cleanup.exception() is not None:
            logger.warning(
                "secret lookup cleanup failed after cancellation (%s)",
                type(cleanup.exception()).__name__,
            )
        raise


async def _spawn_lookup(
    argv: Sequence[str], child_env: dict[str, str], group_marker: str
) -> tuple[asyncio.subprocess.Process, float | None]:
    """Start a lookup command in a group of its own, through the group launcher.

    The launcher keeps a member in the group that teardown can read after the command has
    exited and left only a platform binary behind, about 10 ms per lookup. The spawn is
    shielded: the OS has started the child before the call returns, so a cancellation landing
    inside it would lose the only handle to that group, and the done-callback ends the group
    once the handle arrives.
    """
    spawn = asyncio.ensure_future(
        _spawn_in_group(
            argv,
            child_env,
            group_marker,
            through_launcher=True,
            stdin=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    )
    try:
        return await shield_quietly(spawn)
    except BaseException:
        spawn.add_done_callback(partial(_end_abandoned_spawn, group_marker))
        raise


async def _end_what_is_left(
    proc: asyncio.subprocess.Process, leader_created: float | None, group_marker: str
) -> None:
    """End what a lookup command that has exited left running in its process group.

    A helper the command started and left in its group gets SIGTERM, then SIGKILL after
    :data:`_LEFTOVER_GRACE_SECONDS`, as a flow's command step and a scheduled command do. A
    helper that started a session of its own is not a member and keeps running; gpg-agent,
    rbw-agent and ssh-agent start their own. The group is read while the launcher's sentinel,
    which carries the spawn marker, still proves it is this lookup's, and the sentinel ends
    with it. The command has exited, so what it wrote is already in its output; a failure here
    is logged by its type and the lookup keeps its result.
    """

    async def end() -> None:
        group_witnesses = (
            capture_group_witnesses(
                proc, expected_leader_created=leader_created, expected_marker=group_marker
            )
            if leader_created is not None
            else ()
        )
        try:
            await aterminate_process_group(
                proc, grace=_LEFTOVER_GRACE_SECONDS, group_witnesses=group_witnesses
            )
        finally:
            _close_group_launch(proc)

    try:
        await _await_cleanup(end())
    except Exception as exc:  # noqa: BLE001 -- the command has exited; keep the result
        logger.warning("secret lookup group cleanup failed (%s)", type(exc).__name__)


async def _read_ending_what_is_left(
    proc: asyncio.subprocess.Process,
    read: Callable[[], Awaitable[_T]],
    leader_created: float | None,
    group_marker: str,
) -> tuple[_T, bool]:
    """Read the command's output, ending what it left in its group as soon as it exits.

    A helper the command leaves in its group keeps the command's stdout open unless it sends
    its own output elsewhere, and the output then ends only once that helper has gone. So the
    command's own exit is watched beside the read: when it comes first, the rest of the group
    is ended there, which closes the output and lets the read finish with what the command
    wrote. Returns the read's result and whether the group has been ended.

    When the group cannot be ended, because nothing proves its members are still this
    lookup's or the signal fails, the read keeps waiting for the output's end under the
    lookup's timeout, as it did before the exit was watched: a value whose end was never
    read is not known to be whole, and a helper that exits on its own still closes it.
    """
    reading = asyncio.ensure_future(read())
    exited = asyncio.ensure_future(_await_child_exit(proc))
    try:
        await asyncio.wait({reading, exited}, timeout=None, return_when=asyncio.FIRST_COMPLETED)
        ended = False
        if not reading.done():
            await _end_what_is_left(proc, leader_created, group_marker)
            ended = True
        return await reading, ended
    finally:
        for task in (reading, exited):
            task.cancel()
        await asyncio.gather(reading, exited, return_exceptions=True)


async def _run_lookup(lookup: ResolvedSecretLookup, name: str) -> str | None:
    """Run the lookup for one variable, returning its value or None.

    Nothing derived from the command's own output reaches a log — only the
    program name, the variable name, and the exit status are ever reported,
    since stdout carries the secret on success.
    """
    argv = tuple(arg.replace(_NAME_PLACEHOLDER, name) for arg in lookup.argv)
    program = os.path.basename(argv[0])
    proc = None
    leader_created = None
    # A configured command: it names its own store if it needs one.
    child_env, group_marker = prepare_process_group_env(env_without_state_db_url())
    try:
        proc, leader_created = await _spawn_lookup(argv, child_env, group_marker)
        (stdout_bytes, _), ended = await asyncio.wait_for(
            _read_ending_what_is_left(proc, proc.communicate, leader_created, group_marker),
            timeout=_LOOKUP_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        if proc is not None:
            await _cleanup_after_lookup_failure(proc, leader_created, group_marker)
        logger.warning("secret lookup %s for %s timed out", program, name)
        return None
    except get_cancelled_exc_class():
        if proc is not None:
            try:
                await _await_cleanup(_terminate(proc, leader_created, group_marker))
            except get_cancelled_exc_class():
                pass  # cleanup finished; retain the cancellation already in flight
            except Exception:  # noqa: BLE001 -- cleanup must not replace cancellation
                logger.warning("secret lookup cleanup failed during cancellation")
        raise
    except Exception as exc:  # noqa: BLE001 -- a lookup failure must never block a spawn
        if proc is not None:
            if proc.returncode is None:
                await _cleanup_after_lookup_failure(proc, leader_created, group_marker)
            _close_group_launch(proc)
        # Only the exception type: a message can carry the argv, and the argv
        # carries the variable's location in whatever store is being read.
        logger.warning(
            "secret lookup %s for %s failed to run (%s)", program, name, type(exc).__name__
        )
        return None

    if not ended:
        await _end_what_is_left(proc, leader_created, group_marker)
    if proc.returncode != 0:
        logger.warning("secret lookup %s for %s exited %s", program, name, proc.returncode)
        return None
    return _cli_value(program, name, stdout_bytes)


async def _terminate_draining(
    proc: asyncio.subprocess.Process, leader_created: float | None, group_marker: str
) -> None:
    await _terminate_and_reap(proc, leader_created, group_marker, ignore_drain_failure=False)


@dataclass(frozen=True)
class OneNameLookup:
    """One strict lookup's raw output, or why there is none.

    ``failure`` is one of ``timeout``, ``failed_to_run``, ``exit_nonzero`` or
    ``too_long``; ``value`` is the untouched stdout otherwise.
    """

    value: bytes | None = None
    failure: str | None = None


async def lookup_one_name(
    lookup: ResolvedSecretLookup,
    name: str,
    *,
    env: Mapping[str, str],
    max_bytes: int,
) -> OneNameLookup:
    """Run the lookup for exactly one declared name, reading at most ``max_bytes``.

    The child gets ``env`` (the caller removes what it must not see) and the same
    timeout, process-group cleanup and cancellation handling as the CLI fill.
    Unlike that path the output is returned unstripped and undecoded, and
    nothing about the command or its output is logged; an exception is named
    by its type alone.
    """
    if name not in lookup.names:
        raise ValueError("name is not declared for lookup")
    argv = tuple(arg.replace(_NAME_PLACEHOLDER, name) for arg in lookup.argv)
    proc = None
    leader_created = None
    child_env, group_marker = prepare_process_group_env(env_without_state_db_url(env))

    async def read_bounded(proc: asyncio.subprocess.Process) -> bytes | None:
        out = bytearray()
        chunk = b""
        try:
            while len(out) <= max_bytes:
                chunk = await proc.stdout.read(max_bytes + 1 - len(out))
                if not chunk:
                    break
                out += chunk
            if len(out) > max_bytes:
                return None
            await proc.wait()
            return bytes(out)
        finally:
            # A cancel or a timeout keeps this frame in the traceback it raises, so the
            # output read so far must not stay in its locals.
            out.clear()
            del chunk

    try:
        proc, leader_created = await _spawn_lookup(argv, child_env, group_marker)
        out, ended = await asyncio.wait_for(
            _read_ending_what_is_left(
                proc, partial(read_bounded, proc), leader_created, group_marker
            ),
            timeout=_LOOKUP_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        if proc is not None:
            await _cleanup_after_lookup_failure(proc, leader_created, group_marker)
        return OneNameLookup(failure="timeout")
    except get_cancelled_exc_class():
        if proc is not None:
            try:
                await _await_cleanup(_terminate_draining(proc, leader_created, group_marker))
            except get_cancelled_exc_class():
                pass  # cleanup finished; retain the cancellation already in flight
            except Exception:  # noqa: BLE001 -- cleanup must not replace cancellation
                logger.warning("secret lookup cleanup failed during cancellation")
        raise
    except Exception:  # noqa: BLE001 -- the exception can carry argv; only the outcome leaves
        if proc is not None:
            if proc.returncode is None:
                await _cleanup_after_lookup_failure(proc, leader_created, group_marker)
            _close_group_launch(proc)
        return OneNameLookup(failure="failed_to_run")
    if out is None:
        await _cleanup_after_lookup_failure(proc, leader_created, group_marker)
        return OneNameLookup(failure="too_long")
    if not ended:
        await _end_what_is_left(proc, leader_created, group_marker)
    if proc.returncode != 0:
        return OneNameLookup(failure="exit_nonzero")
    return OneNameLookup(value=out)


def _cli_value(program: str, name: str, stdout_bytes: bytes) -> str | None:
    value = stdout_bytes.decode(errors="replace").strip()
    if not value:
        # Told apart from a failed run on purpose: the command worked and the
        # store holds nothing under that name, which is a configuration answer
        # rather than a broken lookup.
        logger.warning("secret lookup %s for %s returned nothing", program, name)
        return None
    return value


def _routed_account_key_names() -> frozenset[str]:
    # Imported here rather than at module scope, like the settings loader above:
    # this module is reached from the provider spawn path.
    from lionagi.config import settings as app_settings

    return frozenset(account.key_env for account in app_settings.ANTHROPIC_ACCOUNTS)


async def fill_declared_secrets(
    env: Mapping[str, str] | None,
    *,
    settings: dict[str, Any] | None = None,
    account_key_names: frozenset[str] | None = None,
) -> Mapping[str, str] | None:
    """Return the environment a CLI child should get, with declared secrets filled.

    ``env=None`` means the child inherits this process's environment and is
    returned unchanged when there's nothing to add. The spawn helper snapshots
    that ambient environment immediately before injecting its private identity
    marker; an explicit replacement environment is never widened. A variable
    already carrying a value is never looked up or overwritten. A refused lookup
    returns ``env`` unchanged too, but logs the distinction first — otherwise
    the child dies the same way (missing variable) whether the lookup was
    absent or misconfigured, with nothing pointing at the operator's own
    config.

    A declared name that is a routed account's key reference (a ``key_env`` in
    ``ANTHROPIC_ACCOUNTS``; ``account_key_names`` overrides the configured set)
    is never looked up for a CLI child: that key is read by the account router
    alone, for the one request it signs.
    """
    return await _fill_from_resolution(
        env,
        resolve_secret_lookup_config(settings=settings),
        skip=_routed_account_key_names() if account_key_names is None else account_key_names,
    )


async def fill_declared_secrets_and_names(
    env: Mapping[str, str] | None,
    *,
    settings: dict[str, Any] | None = None,
    account_key_names: frozenset[str] | None = None,
) -> tuple[Mapping[str, str] | None, tuple[str, ...]]:
    """The child's environment and the names it was filled against, from one config read.

    The names come back with the environment because callers that both fill and
    redact need them to agree. Filling awaits a lookup, the config is re-read
    from disk on every resolve, and a second resolve after that await can see an
    edit the first did not — handing the child a value the redactor was never
    told about, which is exactly the secret named for its purpose that declaring
    exists to cover. The operator's declaration is what makes a value a secret;
    a name that reads like one is only a guess. A routed account's key reference
    is not filled, as in ``fill_declared_secrets``, but stays among the names, so
    a value the child inherits under it is still redacted.
    """
    resolution = resolve_secret_lookup_config(settings=settings)
    names = () if resolution.lookup is None else resolution.lookup.names
    skip = _routed_account_key_names() if account_key_names is None else account_key_names
    return await _fill_from_resolution(env, resolution, skip=skip), names


async def _fill_from_resolution(
    env: Mapping[str, str] | None,
    resolution: SecretLookupResolution,
    *,
    skip: frozenset[str],
) -> Mapping[str, str] | None:
    lookup = resolution.lookup
    if lookup is None:
        if resolution.reason:
            # The validator already warned that the config is bad. This is the
            # separate statement: and therefore this child gets none of the
            # variables it declared.
            logger.warning(
                "spawning without declared secrets: the configured lookup was "
                "refused (%s), so any variable it would have filled is absent "
                "from this child's environment",
                resolution.reason,
            )
        return env

    source: Mapping[str, str] = os.environ if env is None else env
    missing = [name for name in lookup.names if name not in skip and not source.get(name)]
    if not missing:
        return env

    resolved: dict[str, str] = {}
    for name in missing:
        value = await _run_lookup(lookup, name)
        if value is not None:
            resolved[name] = value
    if not resolved:
        return env

    logger.debug("filled %s from the configured secret lookup", sorted(resolved))
    return {**source, **resolved}


async def _cleanup_after_lookup_failure(
    proc: asyncio.subprocess.Process, leader_created: float | None, group_marker: str
) -> None:
    try:
        await _await_cleanup(_terminate_draining(proc, leader_created, group_marker))
    except Exception:  # noqa: BLE001 -- cleanup errors may contain command arguments or output
        logger.warning("secret lookup cleanup failed")
