# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import logging
import math
import os
import re
import shutil
import signal
import socket
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    MutableMapping,
)
from concurrent.futures import Future
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import partial
from pathlib import Path
from threading import Thread
from typing import Any
from typing import NotRequired as _NotRequired
from typing import TypedDict as _TypedDict
from urllib.parse import unquote

from lionagi._errors import ConfigurationError
from lionagi._provider_errors import ProviderTeardownError, _WorkerSpawnAdmissionError
from lionagi.libs.path_safety import (
    _path_error_category,
    _resolve_allow_missing,
    contain_and_resolve,
    has_traversal,
)
from lionagi.libs.schema.as_readable import as_readable
from lionagi.ln._env import _CREDENTIAL_NAME_RE, _SECRET_ENV_KEY_RE, _sensitive_env_name
from lionagi.ln._proc import (
    _PROCESS_GROUP_MARKER,
    GroupLaunch,
    SignalGate,
    _group_has_members,
    _pop_state_store_settings,
    aterminate_process_group,
    capture_group_witnesses,
    observe_process_group_leader,
    prepare_process_group_env,
    raw_create_time,
    signal_group_if_witnessed,
)
from lionagi.ln._proc import (
    _await_child_exit as _wait_owned_child_exit,
)
from lionagi.ln.concurrency.cancel import CancelScope, move_on_after
from lionagi.ln.concurrency.errors import shield_quietly
from lionagi.ln.concurrency.utils import maybe_await
from lionagi.service.accounts._secret_resolution import (
    _routed_account_key_names,
    fill_declared_secrets_and_names,
)
from lionhub._request_refusals import _cli_preparation_error_type
from lionhub.providers._child_environment import (
    _SECOND_LOGIN,
    Inherited,
    LaunchStop,
    Login,
    _switch,
    inherit,
    refuse_stopped_launch,
    select_no_login,
    stop_words,
    take_inherited_names,
    with_child_values,
)
from lionhub.providers._subagent_admission import (
    ACCOUNT_CAP_ENV,
    ACCOUNT_ENV,
    AGENT_DEPTH_ENV,
    DEFAULT_WORKLOAD,
    account_admission,
    admit_subagent,
    child_agent_depth,
    refuse_nested_agent,
)
from lionhub.state.cli_worker_context import _CliWorkerAdmission, _get_cli_worker_recorder
from lionhub.tools.command_env import withhold_studio_credentials

log = logging.getLogger("lionagi.providers._cli_subprocess")

# Sentinel that means "do not pass stdin to create_subprocess_exec at all"
# (inherits the parent process stdin, matching the old Gemini/Pi behaviour).
_INHERIT_STDIN = object()

# No CLI child is handed the Studio credentials, whatever environment its caller passed.
_withhold_studio_credentials = withhold_studio_credentials


#: The names each CLI provider reads its own login or key from. A child keeps these and no
#: other credential-named variable. Bedrock and Vertex names count only when the run selects
#: that backend.
CLAUDE_CODE_AUTH_ENV = frozenset(
    {"CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"}
)
_CLAUDE_CODE_BACKEND_AUTH_ENV = {
    "CLAUDE_CODE_USE_BEDROCK": frozenset(
        {
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "AWS_BEARER_TOKEN_BEDROCK",
        }
    ),
    "CLAUDE_CODE_USE_VERTEX": frozenset({"GOOGLE_APPLICATION_CREDENTIALS"}),
}
GEMINI_AUTH_ENV = frozenset({"GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"})


def claude_code_auth_env(env: Mapping[str, str] | None) -> frozenset[str]:
    """The Claude Code login names, plus a cloud backend's when *env* selects that backend."""
    source = os.environ if env is None else env
    names = set(CLAUDE_CODE_AUTH_ENV)
    for switch, backend in _CLAUDE_CODE_BACKEND_AUTH_ENV.items():
        # A value with no documented meaning counts as on, so a login is not dropped unsaid.
        if _switch(source, switch) is not False:
            names |= backend
    return frozenset(names)


def _withhold_credentials(
    env: dict[str, str], auth_env: frozenset[str], declared: Iterable[str] = ()
) -> dict[str, str]:
    """Remove every credential variable outside *auth_env* from *env*; return them.

    A credential is a name that reads as one, or a name in *declared*: the secret lookup's
    names, which are secrets because the operator declared them, whatever they are called.
    The process-group marker this module sets is kept: it names the child's group, it is not a
    credential. Names compare without regard to case, as the Studio withhold compares them.
    """
    keep = {name.upper() for name in auth_env} | {_PROCESS_GROUP_MARKER}
    secret = {name.upper() for name in declared}
    withheld = {
        name: value
        for name, value in env.items()
        if name.upper() not in keep
        and (
            name.upper() in secret or _sensitive_env_name(name) or _CREDENTIAL_NAME_RE.search(name)
        )
    }
    for name in withheld:
        del env[name]
    return withheld


def _withhold_from_child(
    env: dict[str, str],
    auth_env: frozenset[str] | Callable[[Mapping[str, str]], frozenset[str]] | None,
    declared: Iterable[str] = (),
) -> dict[str, str]:
    """Remove from *env*, in place, what no child agent is handed; return what was removed.

    Those are the state-store settings, the Studio credentials, and every credential that is not
    one of the provider's own login names. *auth_env* is those names, or a function that reads
    them from *env*; None skips the credential removal. *declared* is the secret lookup's names.
    """
    withheld = _pop_state_store_settings(env)
    withheld.update(_withhold_studio_credentials(env))
    if auth_env is not None:
        names = auth_env(env) if callable(auth_env) else auth_env
        withheld.update(_withhold_credentials(env, frozenset(names), declared))
    return withheld


def _apply_child_env(
    env: Mapping[str, str] | None,
    inherited: frozenset[str] | None,
    select_login: Callable[[Mapping[str, str]], Login] | None,
    auth_env: Iterable[str] | Callable[[Mapping[str, str]], Iterable[str]] | None,
    declared: Iterable[str],
) -> tuple[
    Mapping[str, str] | None,
    Iterable[str] | Callable[[Mapping[str, str]], Iterable[str]] | None,
]:
    """*env* and *auth_env* as the user's ``child_env`` setting leaves them.

    In ``inherit`` mode both come back unchanged, and the first launch the list would change is
    logged. In ``allow-list`` mode the list decides which of the *inherited* names stay; None says a
    caller built the whole mapping, which the list does not filter. A name a caller chose keeps
    today's rule. A program with no *select_login* is refused, since its login cannot be told from
    the others.
    """
    from lionhub.agent._child_env_settings import ALLOW_LIST, resolve_child_env

    settings = resolve_child_env(declared=declared)
    if inherited is None:
        return env, auth_env
    if settings.mode != ALLOW_LIST:
        if select_login is not None:
            _warn_of_the_list(env, inherited, select_login, auth_env, settings.passed, declared)
        return env, auth_env
    if select_login is None:
        raise ConfigurationError("child_env mode allow-list is not available for this program.")
    source = dict(os.environ if env is None else env)
    login, result = judge_child_env(
        source, inherited, select_login, passed=settings.passed, declared=declared
    )
    refuse_stopped_launch(result.stops)
    # The lookup fills declared names, so what is neither inherited nor declared was chosen.
    secret = {name.upper() for name in declared}
    chosen = {name for name in source if name not in inherited and name.upper() not in secret}
    today = frozenset((auth_env(source) if callable(auth_env) else auth_env) or ())
    child = {n: v for n, v in source.items() if n not in inherited and n not in login.carried}
    child.update(result.env)
    child.update(login.added)
    return child, login.selected | settings.passed | (today & chosen)


def judge_child_env(
    source: Mapping[str, str],
    inherited: frozenset[str],
    select_login: Callable[[Mapping[str, str]], Login],
    *,
    passed: frozenset[str],
    declared: Iterable[str],
) -> tuple[Login, Inherited]:
    """The login a child handed *source* would use, and what the list keeps of the *inherited*
    names. A launch, its warning and the preview all read this one answer."""
    login = select_login(source)
    kept = {name: value for name, value in source.items() if name in inherited}
    result = inherit({**kept, **login.carried}, login, passed=passed, declared=declared)
    # An account's environment is built without the other logins, whose names stay on the record.
    second = tuple(
        name
        for name in sorted((inherited - source.keys()) & login.alternatives & passed)
        if os.environ.get(name, "").strip()
    )
    if second:
        result = replace(result, stops=(*result.stops, LaunchStop(second, _SECOND_LOGIN)))
    left_out = {name: why for name, why in result.left_out.items() if name not in login.added}
    return login, replace(result, left_out=left_out)


def withheld_today(
    source: Mapping[str, str],
    auth_env: Iterable[str] | Callable[[Mapping[str, str]], Iterable[str]] | None,
    declared: Iterable[str],
) -> frozenset[str]:
    """The names of *source* no child is handed in either mode."""
    return frozenset(_withhold_from_child(dict(source), auth_env, declared))


#: Set once this process has said what the list would change.
_warned_of_the_list = False


def _warn_of_the_list(
    env: Mapping[str, str] | None,
    inherited: frozenset[str],
    select_login: Callable[[Mapping[str, str]], Login],
    auth_env: Iterable[str] | Callable[[Mapping[str, str]], Iterable[str]] | None,
    passed: frozenset[str],
    declared: Iterable[str],
) -> None:
    """Log, once per process, that ``allow-list`` would change this launch. Names, never a value;
    and the launch goes on whatever happens here."""
    global _warned_of_the_list
    if _warned_of_the_list:
        return
    source = dict(os.environ if env is None else env)
    try:
        _, result = judge_child_env(
            source, inherited, select_login, passed=passed, declared=declared
        )
        lost = len(result.left_out.keys() - withheld_today(source, auth_env, declared))
        stops = "; ".join(map(stop_words, result.stops))
    except ConfigurationError as exc:
        lost, stops = 0, str(exc)
    except Exception as exc:  # noqa: BLE001 - a notice must not stop a launch
        log.debug("the child_env notice was skipped (%s)", type(exc).__name__)
        return
    changes = [f"lose {lost} of the variables it inherits"] if lost else []
    if stops:
        changes.append(f"not start ({stops})")
    if not changes:
        return
    _warned_of_the_list = True
    log.warning(
        "child_env: under mode allow-list, which a later release makes the default, this agent "
        "would %s. `li doctor --child-env` names each variable.",
        " and ".join(changes),
    )


def command_env(
    env: Mapping[str, str] | None = None,
    select_login: Callable[[Mapping[str, str]], Login] | None = None,
) -> dict[str, str]:
    """The environment for a provider command that is not an agent run: a version read or a listing.

    *env* is as for ``with_child_values``. In ``inherit`` mode it comes back whole. In ``allow-list``
    mode the list applies, with the login *select_login* picks; without one the command is handed no
    login, and nothing stops it, since the run it belongs to reports the same variable.
    """
    from lionagi.service.accounts._secret_resolution import resolve_secret_lookup_config
    from lionagi.settings import SettingsLocationError
    from lionhub.agent._child_env_settings import ALLOW_LIST, resolve_child_env

    built = with_child_values(env)
    inherited = take_inherited_names(built)
    try:
        lookup = resolve_secret_lookup_config().lookup
    except SettingsLocationError as exc:
        raise ConfigurationError(str(exc)) from None
    declared = () if lookup is None else lookup.names
    if select_login is not None:
        listed, _ = _apply_child_env(built, inherited, select_login, None, declared)
        return dict(listed or {})
    settings = resolve_child_env(declared=declared)
    if settings.mode != ALLOW_LIST or inherited is None:
        return built
    source = {name: value for name, value in built.items() if name in inherited}
    login = select_no_login(source)
    kept = inherit(source, login, passed=settings.passed, declared=declared).env
    return {
        name: value
        for name, value in built.items()
        if name in kept or (name not in inherited and name not in login.alternatives)
    }


def spawned_pgid(pid: int) -> int:
    """The process group of a just-spawned child.

    Falls back to the child's own pid: every spawn here uses
    ``start_new_session``, so the child leads its own group and that pid IS
    the group id whenever the read fails because the child has already
    exited.
    """
    try:
        return os.getpgid(pid)
    except OSError:
        return pid


def spawned_create_time(pid: int) -> float | None:
    """When the process at *pid* started, or None if that cannot be established.

    None means "no identity was captured," not a statement about the child.
    See docs/internals/providers.md#cli-subprocess-lifecycle.
    """
    import psutil

    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return raw_create_time(proc)
    except (psutil.Error, OSError):
        return None


@dataclass(frozen=True)
class SpawnedProcess:
    """The identity of a CLI child, as read at the moment it came into being.

    A consumer acting on this later must re-verify ``create_time`` against a
    live read and refuse to signal when they disagree or it is None — pid and
    pgid are both recyclable. The group is the initial one and is not a
    containment boundary: a descendant that calls ``setsid()`` leaves it.
    See docs/internals/providers.md#cli-subprocess-lifecycle.
    """

    pid: int
    pgid: int
    create_time: float | None
    # Runtime-only proof used by teardown after the leader has been reaped.
    # Hidden from the callback's representation and equality so the public
    # identity remains pid/pgid/start-time.
    _group_marker: str | None = field(default=None, repr=False, compare=False)


class _ChildGroupCleanup(Enum):
    CONFIRMED_EMPTY = "confirmed-empty"
    UNCONFIRMED = "unconfirmed"


_RETAINED_CLI_TASKS: set[asyncio.Future] = set()


def _forget_cli_task(task: asyncio.Future) -> None:
    _RETAINED_CLI_TASKS.discard(task)
    if not task.cancelled():
        task.exception()


def _retain_cli_task(task: asyncio.Future, admission: _CliWorkerAdmission | None) -> None:
    # The event loop alone holds weak task references. This also owns cleanup
    # for an explicitly unpersisted launch, which has no durable owner token.
    _RETAINED_CLI_TASKS.add(task)
    task.add_done_callback(_forget_cli_task)
    if admission is not None:
        admission.retain(task)


def _group_cleanup_outcome(proc: Any, spawned: SpawnedProcess | None = None) -> _ChildGroupCleanup:
    """Read absence for an owned own-session child; never authorize a signal."""
    pid = getattr(proc, "pid", None)
    if type(pid) is not int or pid <= 1 or type(getattr(proc, "returncode", None)) is not int:
        return _ChildGroupCleanup.UNCONFIRMED
    if spawned is not None and (spawned.pid != pid or spawned.pgid != pid):
        return _ChildGroupCleanup.UNCONFIRMED
    try:
        absent = not _group_has_members(pid)
    except Exception:
        return _ChildGroupCleanup.UNCONFIRMED
    return _ChildGroupCleanup.CONFIRMED_EMPTY if absent else _ChildGroupCleanup.UNCONFIRMED


def _finish_child_lease(
    lease: Any,
    outcome: _ChildGroupCleanup,
    *,
    launch_outcome: bool = False,
    witnesses: tuple[tuple[int, float], ...] | None = None,
) -> None:
    witness_note = f"; frozen witnesses: {witnesses!r}" if witnesses is not None else ""
    if outcome is _ChildGroupCleanup.CONFIRMED_EMPTY:
        lease.release()
    elif lease.slots:
        # Unlocking a child-only record is unsafe once that child exits: a
        # descendant may remain, while the next admission considers it free.
        # Keep the existing raw-fd holder locks; only holder exit drops them.
        # The mark lets a status read show these slots as pending cleanup.
        lease.mark_cleanup_pending()
        pools = ", ".join(sorted({getattr(slot, "pool", "unknown") for slot in lease.slots}))
        label = (
            "CLI launch outcome unconfirmed"
            if launch_outcome
            else "CLI child group cleanup remains unconfirmed"
        )
        log.warning(
            "%s; its subagent slots stay held until this process exits (pools: %s)%s",
            label,
            pools,
            witness_note,
        )
    else:
        label = (
            "CLI launch outcome unconfirmed"
            if launch_outcome
            else "CLI child group cleanup remains unconfirmed"
        )
        log.warning("%s; no capped pools are held%s", label, witness_note)


def resolve_cli_program(program: str, *, cwd: Path | None, env: Mapping[str, str]) -> str | None:
    """The executable a spawn of ``program`` in ``cwd`` with ``env`` would run, or None.

    A name with a directory part is taken as a path (a relative one against the child's working
    directory); a bare name is looked up on the ``PATH`` in ``env``. This is the lookup the spawn
    admission uses, shared so that a check made on the executable names the file that runs.
    """
    child_cwd = None

    def child_path(value: str) -> str:
        nonlocal child_cwd
        if os.path.isabs(value):
            return value
        if child_cwd is None:
            child_cwd = os.path.realpath(os.fspath(cwd) if cwd is not None else os.getcwd())
        return os.path.join(child_cwd, value)

    if os.path.dirname(program):
        candidate = child_path(program)
        usable = (
            os.path.exists(candidate)
            and os.access(candidate, os.X_OK)
            and not os.path.isdir(candidate)
        )
        return candidate if usable else None
    path = env.get("PATH", os.defpath)
    # Empty PATH components name the child's cwd, including PATH=''.
    # Passing absolute components to which also avoids the parent's cwd.
    search = os.pathsep.join(child_path(part) for part in path.split(os.pathsep))
    return shutil.which(program, mode=os.X_OK, path=search)


def _require_cli_executable(cmd: list[str], *, cwd: Path | None, env: Mapping[str, str]) -> None:
    """Refuse an unresolved executable before attempting an OS launch."""
    try:
        if not cmd or not isinstance(cmd[0], str) or not cmd[0]:
            raise ValueError("a CLI executable is required")
        if resolve_cli_program(cmd[0], cwd=cwd, env=env) is None:
            raise ValueError("the CLI executable is unavailable")
    except Exception as exc:
        raise _WorkerSpawnAdmissionError("CLI executable is unavailable before launch") from exc


def _worker_spawn_identity(spawned: SpawnedProcess) -> dict[str, object]:
    try:
        import psutil

        host = socket.gethostname()
        boot = psutil.boot_time()
        created = spawned.create_time
        if (
            type(spawned.pid) is not int
            or spawned.pid <= 1
            or type(spawned.pgid) is not int
            or spawned.pgid != spawned.pid
            or type(created) not in (int, float)
            or not math.isfinite(created)
            or type(boot) not in (int, float)
            or not math.isfinite(boot)
            or not isinstance(host, str)
            or not host.strip()
        ):
            raise ValueError("incomplete local worker identity")
        return {
            "pid": spawned.pid,
            "pgid": spawned.pgid,
            "pid_create_time": float(created),
            "pid_host": host,
            "pid_boot_time": float(boot),
            "process_identity_mode": "local",
        }
    except Exception as exc:
        raise _WorkerSpawnAdmissionError("local worker spawn identity could not be read") from exc


# Engine runs bind this observer only while creating their run task. Context
# propagation then associates every descendant CLI spawn with that one run,
# including providers whose public request model has no ``on_spawn`` field.
# The process handle stays runtime-only and never crosses the public callback.
_RUN_CLI_SPAWN_OBSERVER: ContextVar[
    Callable[[Any, SpawnedProcess], None | Awaitable[None]] | None
] = ContextVar("lionagi_run_cli_spawn_observer", default=None)


@contextlib.contextmanager
def _observe_run_cli_spawns(
    observer: Callable[[Any, SpawnedProcess], None | Awaitable[None]],
):
    """Bind a run-local CLI spawn observer for tasks created in this context."""

    token = _RUN_CLI_SPAWN_OBSERVER.set(observer)
    try:
        yield
    finally:
        _RUN_CLI_SPAWN_OBSERVER.reset(token)


class Redacted:
    """A runtime-only value, wrapped so that nothing can print or serialize it.

    Deliberately not a mapping, so ``err.json()`` (which walks a structure)
    has nothing to walk, same as ``repr()``-based channels.
    See docs/internals/providers.md#cli-subprocess-lifecycle.
    """

    __slots__ = ("_value", "_label")

    def __init__(self, value, label: str) -> None:
        self._value = value
        self._label = label

    def reveal(self):
        return self._value

    def __repr__(self) -> str:
        if isinstance(self._value, Mapping):
            return f"<{self._label}: {len(self._value)} variable(s)>"
        return f"<{self._label}: redacted>"

    __str__ = __repr__


def reveal_redacted(value):
    """The value inside a ``Redacted`` wrapper, or the value unchanged.

    ``redact_runtime_fields_in_place`` runs at the TOP of every model-level
    ``mode="before"`` validator, so any validator after the first one sees the
    wrapper where the caller passed a mapping. ``Redacted`` is deliberately not
    a mapping, so a reader that forgets this gets a silent miss rather than an
    error — a validator asking ``isinstance(env, Mapping)`` simply decides the
    caller supplied nothing. Code that needs to READ such a field goes through
    here; nothing revealed this way may be printed, logged, or serialized.
    """
    return value.reveal() if isinstance(value, Redacted) else value


def raise_if_env_is_not_a_string_map(value: Mapping) -> None:
    """Reject a malformed environment without quoting anything out of it.

    Nothing from the mapping is printed: each bad entry is reported by its
    position and the type that is wrong. A key can carry a credential as easily
    as a value (a token pasted where a name belongs, ``NAME=value`` written as a
    name), and no test of a key's shape tells the two apart. Raises TypeError,
    not ValueError — pydantic quotes a ValueError's rejected input verbatim into
    the error.
    """
    bad: list[str] = []
    for index, (key, val) in enumerate(value.items()):
        # `issubclass(type(x), str)`, never `isinstance`: a type whose `__class__` merely
        # answers `str` passes `isinstance` and is then rendered by pydantic, which
        # quotes the value.
        if not issubclass(type(key), str):
            bad.append(f"entry {index} (key is {type(key).__name__})")
        elif not issubclass(type(val), str):
            bad.append(f"entry {index} (value is {type(val).__name__})")
    if bad:
        raise TypeError("env must map strings to strings; these entries do not: " + ", ".join(bad))
    unencodable = unencodable_env_entry(value)
    if unencodable is not None:
        raise TypeError(_unencodable_env_message(unencodable))


def unencodable_env_entry(env: Mapping[str, str]) -> str | None:
    """The first key or value of a string environment the spawn cannot encode, named by
    its position, else None.

    On POSIX a surrogate escape (U+DC80 to U+DCFF) passes as the byte it stands for and any
    other lone surrogate fails. The codec's error holds the whole key or value, which can be a
    credential, so only the position is returned, and the caller raises its refusal after
    this handler has ended.

    The text is read as ``env_as_the_spawn_encodes_it`` reads it: ``os.fsencode`` calls a
    ``str`` subclass's own ``encode`` and answers with whatever it returns, so a ``bytes``
    answer is taken through the base type's own slice, decoded, reduced to a plain ``str``
    and encoded again here. The bytes that answer for the entry are then the bytes the spawn
    would send, not the first encoder's own answer. An encoder that raises anything at all —
    an answer that is not text or bytes, a path-like read that fails, a value whose own
    method raises — is refused by position and type with ``TypeError``; the error it raised
    is neither kept as the refusal's context nor reachable through its message or ``args``.
    """
    for index, (key, val) in enumerate(env.items()):
        for part, item in (("key", key), ("value", val)):
            unreadable = False
            try:
                encoded = os.fsencode(item)
                if isinstance(encoded, bytes):
                    encoded = bytes.__getitem__(encoded, slice(None))
                os.fsencode(str.__str__(os.fsdecode(encoded)))
            except UnicodeEncodeError:
                return f"The environment entry {index} {part}"
            except Exception:
                # Any other exception an encoder raises is refused by position and type.
                # The value's own text is not carried: the exception that was caught may
                # hold it in its message or its args, and raising inside this handler
                # would chain the refusal to it.
                unreadable = True
            if unreadable:
                # Raised after the handler, so the refusal keeps no error as its context;
                # the wording is the spawn copy's own refusal for the same entry.
                raise TypeError(
                    f"The environment entry {index} {part}, of type {type(item).__name__}, "
                    "could not be read as text, so it cannot be passed to a CLI process."
                )
    return None


def env_as_the_spawn_encodes_it(env: Mapping) -> dict[str, str]:
    """``env`` copied once, each key and value read once and kept as the text of the bytes
    the spawn passes.

    The spawn builds the process environment from a copy of the mapping
    (``prepare_process_group_env``), and on POSIX the subprocess module encodes every key and
    value of that copy with ``os.fsencode``. Doing both here, once, and handing this copy to
    the spawn means every entry the caller passes is read and checked here once, and the spawn
    is handed that read, whatever a view of the mapping or a path-like value answers on a
    later read. The secret fill and the process-group marker add or replace entries after this
    check; both are text the codec cannot refuse, so neither can fail it. On POSIX a surrogate
    escape (U+DC80 to U+DCFF) passes as the byte it stands for, so the spawn encodes the copy
    to the same bytes.

    A key or value that cannot be encoded, or whose read raises an ``Exception``, is refused by
    its position: the codec's error, or the error a path-like value raises, can hold the whole
    key or value, which can be a credential, so the refusal is raised after that handler has
    ended and carries no part of it. A read that raised ``TypeError`` is refused with
    ``TypeError``, any other with ``ValueError``. A value that is ``bytes`` is read as the
    bytes it holds, taken through the base ``bytes`` type's own slice, so a subclass's own
    ``decode``, ``__bytes__``, ``__getitem__``, ``__len__`` and ``__index__`` do not run and
    cannot change the text or fail the read. Two keys that encode to the same bytes name one
    variable: the pair is taken when their values are equal, since the process then has one
    well-defined value to read, and refused by position when they differ. An exception that
    is not an ``Exception``, or one the caller's own mapping raises while ``dict()`` copies
    it, propagates unchanged.
    """
    copied: dict[str, str] = {}
    first_index: dict[str, int] = {}
    for index, (key, val) in enumerate(dict(env).items()):
        texts: list[str] = []
        for part, item in (("key", key), ("value", val)):
            refusal = None
            refused_as: type[Exception] = ValueError
            try:
                # The spawn concatenates the encoded entries, so a bytes value is read as the
                # bytes it holds, taken through the base type's own slice: a subclass's own
                # ``decode``, ``__bytes__`` or ``__getitem__`` cannot change or fail the read.
                encoded = os.fsencode(item)
                if isinstance(encoded, bytes):
                    encoded = bytes.__getitem__(encoded, slice(None))
                # ``os.fsencode`` calls a str subclass's own ``encode`` and ``os.fsdecode``
                # hands its answer back unchecked, so the text is reduced to a plain ``str``
                # and encoded again here: the bytes checked are the bytes the spawn builds
                # from this copy, and an encoder that answers a lone surrogate is refused
                # here rather than failing the spawn's own encode with the value on it.
                text = str.__str__(os.fsdecode(encoded))
                os.fsencode(text)
                texts.append(text)
            except UnicodeEncodeError:
                refusal = _unencodable_env_message(f"The environment entry {index} {part}")
            except Exception as exc:
                if isinstance(exc, TypeError):
                    refused_as = TypeError
                refusal = (
                    f"The environment entry {index} {part}, of type {type(item).__name__}, "
                    "could not be read as text, so it cannot be passed to a CLI process."
                )
            if refusal is not None:
                raise refused_as(refusal)
        named_at = first_index.get(texts[0])
        if named_at is not None and copied[texts[0]] != texts[1]:
            raise ValueError(
                f"The environment entries {named_at} and {index} name the same "
                "variable once encoded, so they cannot be passed to a CLI process."
            )
        first_index.setdefault(texts[0], index)
        copied[texts[0]] = texts[1]
    return copied


def _unencodable_env_message(what: str) -> str:
    return (
        f"{what} holds a character the process environment cannot encode: a lone "
        "surrogate cannot be passed to a CLI process."
    )


def redact_runtime_fields_in_place(data) -> None:
    """Wrap ``env``/``on_spawn`` in a raw request mapping so nothing can print
    or serialize them. Called at the top of every model-level
    ``mode="before"`` validator, the one place that holds pydantic's WHOLE raw
    input on a failing validation. Substitution must happen in place, since
    pydantic keeps the object passed INTO the failing validator on the error —
    handing back a sanitized copy changes nothing about what the error holds.
    An immutable mapping is therefore refused (TypeError, not ValueError —
    pydantic quotes a ValueError's input verbatim), not silently skipped.
    See docs/internals/providers.md#cli-subprocess-lifecycle.
    """
    if not isinstance(data, Mapping):
        return
    present = [
        name
        for name in ("env", "on_spawn")
        if data.get(name) is not None and not isinstance(data.get(name), Redacted)
    ]
    if not present:
        return
    try:
        for name in present:
            data[name] = Redacted(data[name], name)
    except TypeError:
        raise TypeError(
            f"{type(data).__name__} is read-only, so the runtime-only field(s) "
            f"{', '.join(present)} cannot be replaced before validation. These carry a "
            "child environment and a spawn callback, and a validation error would "
            "render the mapping verbatim. Pass a mutable mapping."
        ) from None


class _KeptInput:
    """A child's input pipe whose read end this process keeps open after the spawn.

    A prompt that fits in the pipe is written in full whether or not the child reads it, so
    the write cannot show that the child stopped reading. While this process holds the read
    end, the bytes the child never read are still in the pipe when it exits, and
    :meth:`unread` counts them.
    """

    def __init__(self, read_fd: int, write_fd: int) -> None:
        self._read_fd: int | None = read_fd
        self._write_fd: int | None = write_fd
        self._transport: asyncio.WriteTransport | None = None

    async def open_writer(self) -> asyncio.StreamWriter:
        """A stream writer on the write end, which it then owns."""
        fd, self._write_fd = self._write_fd, None
        if fd is None:
            raise RuntimeError("the input pipe's write end is already open or closed")
        loop = asyncio.get_running_loop()
        try:
            pipe = os.fdopen(fd, "wb", buffering=0)
        except BaseException:
            os.close(fd)
            raise
        try:
            transport, protocol = await loop.connect_write_pipe(
                lambda: asyncio.streams.FlowControlMixin(loop=loop), pipe
            )
        except BaseException:
            pipe.close()
            raise
        self._transport = transport
        return asyncio.StreamWriter(transport, protocol, None, loop)

    def unread(self) -> int | None:
        """Bytes still in the pipe, or None when the count cannot be read."""
        if self._read_fd is None:
            return None
        try:
            import fcntl
            import struct
            import termios

            raw = fcntl.ioctl(self._read_fd, termios.FIONREAD, bytes(4))
        except (ImportError, OSError):
            return None
        return struct.unpack("i", raw)[0]

    def close_read_end(self) -> None:
        """Close the read end: with no reader left, a write waiting on a full pipe fails at once."""
        fd, self._read_fd = self._read_fd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

    def close(self) -> None:
        self.close_read_end()
        fd, self._write_fd = self._write_fd, None
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        if self._transport is not None:
            self._transport.close()


def _close_group_launch(proc: Any) -> bool:
    """Close the lifeline of *proc*'s group sentinel; whether *proc* was started with one.

    The input pipe ends this process kept for *proc* (:class:`_KeptInput`) close here too.
    """
    kept = getattr(proc, "_lionagi_kept_input", None)
    if isinstance(kept, _KeptInput):
        kept.close()
    launch = getattr(proc, "_lionagi_group_launch", None)
    if not isinstance(launch, GroupLaunch):
        return False
    launch.close()
    return True


@dataclass
class _PublishedChild:
    """A spawned child, handed to its caller as soon as the create call returns it.

    The spawn task still waits after that (for the exec, the start time, the worker record).
    A caller that unwinds in that wait ends the child itself, in its own frame, through
    :func:`_end_published_child`: a callback on the spawn task would wait for an event loop
    that may never run again, as when the loop is closed or the process leaves with
    ``os._exit``. The caller reads the group's identity there, as the spawn task would, and
    ends the whole group by it, so a member the child has already started goes too; where
    the identity cannot be read, only the child is signalled. Whatever the spawn task reads
    of the group afterwards, the late-spawn cleanup and the failure path end what is left of
    it by that, as for any abandoned spawn. ``ended`` tells the failure path that the child
    itself was signalled already.
    """

    marker: str
    proc: Any = None
    ended: bool = False


def _end_published_child(published: _PublishedChild) -> None:
    """End a published child once, synchronously, with what can be read of its group now.

    The spawn task may still be establishing identity, so read it here the same way
    (:func:`observe_spawned`, then the start-time witnesses). With it the whole group is
    ended, a member the child already started included; without it only the child is
    signalled, and its sentinel ends with the lifeline. The launch is left open, since the
    spawn task may still be reading its exec status; whoever settles the child closes it.
    """
    if published.ended or published.proc is None:
        return
    published.ended = True
    proc = published.proc
    try:
        witnesses = _witnesses_for_spawn(
            proc, observe_spawned(proc.pid, expected_marker=published.marker)
        )
    except Exception:
        witnesses = ()
    _end_group_with_evidence(proc, witnesses)


async def _settle_published_child(proc: Any, spawned: SpawnedProcess | None) -> _ChildGroupCleanup:
    """Settle a child the caller already signalled: close its lifeline, give its group a
    bounded moment to empty, and read the outcome. Nothing is signalled here."""
    _close_group_launch(proc)
    with CancelScope(shield=True), move_on_after(5.0):
        await _wait_owned_child_exit(proc)
        await _wait_group_empty(proc.pid)
    return _group_cleanup_outcome(proc, spawned)


def _kill_abandoned_spawn(task: asyncio.Future) -> _ChildGroupCleanup:
    """End the group of a child nobody is left to receive.

    Used by retained late cleanup after the awaiting coroutine has unwound
    by the time this fires. The shield keeps the creation call running through
    a cancellation of its caller, so the handle still arrives here. A spawn
    task that is itself cancelled is a known, unclosed hole (logged, not
    silently passed over): the child may exist but its pid was never returned
    to this process, so only its direct-child transport gets closed, never its
    group. See docs/internals/providers.md#cli-subprocess-lifecycle.
    """
    if task.cancelled():
        log.warning(
            "the spawn task was cancelled before it produced a handle. If the OS had "
            "already created the child, nothing in this process can reach it: the pid "
            "was never returned to anyone. asyncio closes the transport on this path, "
            "which ends the direct child but not the group it leads"
        )
        return _ChildGroupCleanup.UNCONFIRMED
    if task.exception() is not None:
        return _ChildGroupCleanup.UNCONFIRMED
    # Identity was captured inside the spawn task, before its result became
    # visible to this potentially-late callback. Deriving it here would let a
    # reaped child's recycled pid describe a stranger.
    proc, spawned = task.result()
    witnesses = _witnesses_for_spawn(proc, spawned)
    if spawned._group_marker is None:
        _end_group_with_evidence(proc, witnesses)
    else:
        _end_group_with_evidence(
            proc,
            witnesses,
            expected_marker=spawned._group_marker,
        )
    _close_group_launch(proc)
    return _group_cleanup_outcome(proc, spawned)


async def _cleanup_abandoned_spawn(
    task: asyncio.Future,
    lease: Any,
    admission: _CliWorkerAdmission | None,
    *,
    start_gate: asyncio.Event,
    entered: asyncio.Event,
) -> None:
    try:
        await start_gate.wait()
        entered.set()
        # Group-wide by the spawn's identity, also when the caller's unwind has signalled the
        # child alone already (_end_published_child): a member the child started before that
        # signal is still in the group.
        outcome = _kill_abandoned_spawn(task)
        if not task.cancelled() and task.exception() is None:
            proc, spawned = task.result()
            if outcome is not _ChildGroupCleanup.CONFIRMED_EMPTY:
                # The immediate witnessed kill above is the existing late-child
                # backstop. Reuse the bounded child-exit poll, not a pipe wait.
                with move_on_after(5.0):
                    await _wait_owned_child_exit(proc)
                    # A member the kill reached, and the sentinel whose lifeline it closed,
                    # leave the group a moment later; the group is read once they have.
                    await _wait_group_empty(proc.pid)
                outcome = _group_cleanup_outcome(proc, spawned)
        if outcome is _ChildGroupCleanup.CONFIRMED_EMPTY:
            _finish_child_lease(lease, outcome)
        else:
            raise ProviderTeardownError("abandoned CLI child group cleanup remains unconfirmed")
    except BaseException:
        # The original consumer already has its failure/cancellation. Keep its
        # lease and surface the separate bounded cleanup failure safely.
        _finish_child_lease(lease, _ChildGroupCleanup.UNCONFIRMED)
        log.warning("could not end the group of a child whose spawn was abandoned")
        raise
    finally:
        if admission is not None:
            admission.finish()


def _witnesses_for_spawn(proc: Any, spawned: SpawnedProcess) -> tuple[tuple[int, float], ...]:
    """Expand one spawn identity into frozen group-member witnesses."""
    pid = getattr(proc, "pid", None)
    if spawned.create_time is None or spawned.pid != pid or spawned.pgid != pid:
        return ()
    if spawned._group_marker is None:
        return capture_group_witnesses(
            proc,
            expected_leader_created=spawned.create_time,
        )
    return capture_group_witnesses(
        proc,
        expected_leader_created=spawned.create_time,
        expected_marker=spawned._group_marker,
    )


def _end_group_with_evidence(
    proc: Any,
    witnesses: tuple[tuple[int, float], ...] = (),
    *,
    expected_marker: str | None = None,
    signal_gate: SignalGate | None = None,
) -> str:
    """Synchronously end a group only through frozen spawn-time evidence.

    ``returncode`` is deliberately irrelevant: a child watcher may already
    have reaped the pid before the event loop publishes its return code. A
    matching start-time witness is the only group-wide authority here.
    See docs/internals/providers.md#cli-subprocess-lifecycle.

    ``expected_marker`` is accepted for call-site compatibility and is not
    read. The marker is verified where the witnesses are captured, so by the
    time it reaches here the witness set either proves the group is ours or
    nothing does; re-checking a name at signal time would add no authority.
    """
    pgid = getattr(proc, "pid", None)
    sigkill = getattr(signal, "SIGKILL", None)
    signalled = False
    try:
        if sigkill is not None:
            if signal_gate is None:
                signalled = signal_group_if_witnessed(pgid, witnesses, sigkill)
            else:
                signalled = signal_gate.run(
                    lambda: signal_group_if_witnessed(pgid, witnesses, sigkill), skipped=False
                )
    finally:
        # The child's own kill does not depend on the group signal succeeding.
        with contextlib.suppress(ProcessLookupError, OSError):
            if signal_gate is None:
                proc.kill()
            else:
                signal_gate.run(proc.kill, skipped=None)
    return "killed-witnessed" if signalled else "unproven"


_GROUP_EXIT_POLL_SECONDS = 0.02
# How long teardown waits for a group's sentinel to leave once its lifeline is closed. The
# sentinel is already blocked reading the lifeline, so it exits as soon as it sees end of file.
_SENTINEL_EXIT_SECONDS = 1.0


async def _wait_group_empty(pgid: int) -> None:
    """Poll until group *pgid* has no member or cannot be read; the caller bounds the wait.

    A number that is not a child's pid (not an int, or init's 1 and below) is never probed,
    as everywhere else a group number reaches ``os.killpg``.
    """
    if type(pgid) is not int or pgid <= 1:
        return
    while True:
        try:
            if not _group_has_members(pgid):
                return
        except Exception:
            return
        await asyncio.sleep(_GROUP_EXIT_POLL_SECONDS)


async def end_child_group(
    proc: Any,
    *,
    grace: float = 5.0,
    spawned: SpawnedProcess | None = None,
    witnesses: tuple[tuple[int, float], ...] | None = None,
    signal_gate: SignalGate | None = None,
) -> _ChildGroupCleanup:
    """End every member of the child's group, and survive being cancelled.

    Drains the GROUP, not just the process — a descendant ignoring SIGTERM can
    outlive a parent that doesn't. The graceful helper freezes member identities
    while the child still anchors its group, then revalidates a frozen witness
    before delayed escalation. After reaping, no fresh numeric scan may replace
    that evidence. A synchronous witness-gated kill in ``finally`` remains the
    backstop when a second cancellation interposes.
    See docs/internals/providers.md#cli-subprocess-lifecycle.
    """
    if witnesses is None:
        witnesses = _witnesses_for_spawn(proc, spawned) if spawned is not None else ()
    # The paired branches below look like duplication -- every callee here
    # IGNORES ``expected_marker``, since the marker is verified where the
    # witnesses are captured -- but omitting the keyword and passing it as None
    # are not the same call, and the difference is observable to anything that
    # substitutes one of these functions. Collapsing them breaks
    # test_graceful_teardown_does_not_repeat_a_numeric_sweep_after_reaping,
    # whose double declares only ``(child, *, grace, group_witnesses)`` on
    # purpose, so it pins the call shape as well as the behaviour. The
    # branching stays, and the parameter is documented as compatibility-only at
    # each definition rather than removed, which is the wider change.
    expected_marker = spawned._group_marker if spawned is not None else None
    swept = False
    async_kwargs: dict[str, Any] = {}
    sync_kwargs: dict[str, Any] = {}
    if signal_gate is not None:
        async_kwargs["signal_gate"] = signal_gate
        sync_kwargs["signal_gate"] = signal_gate
    try:
        if getattr(proc, "returncode", None) is None:
            if not witnesses:
                # The leader alone gets signalled below. Signalling the group
                # without a matching member identity could reach a recycled
                # PGID, so that stays refused; saying so is what keeps a
                # surviving descendant from passing as a clean teardown.
                log.warning(
                    "no member of process group %s could be confirmed as this run's, so "
                    "only the CLI child %s is signalled; other members of the group may "
                    "still be running",
                    spawned.pgid if spawned is not None else getattr(proc, "pid", None),
                    getattr(proc, "pid", None),
                )
            if expected_marker is None:
                await aterminate_process_group(
                    proc,
                    grace=grace,
                    group_witnesses=witnesses,
                    **async_kwargs,
                )
            else:
                await aterminate_process_group(
                    proc,
                    grace=grace,
                    group_witnesses=witnesses,
                    expected_marker=expected_marker,
                    **async_kwargs,
                )
            if witnesses:
                # The forced kill waits for the child alone. A member it killed
                # still answers the group probe until it is reaped, by init once
                # the child is gone, so absence is read after the same bounded
                # wait as below rather than at the instant the child exits.
                with move_on_after(grace):
                    while _group_has_members(proc.pid):
                        await asyncio.sleep(_GROUP_EXIT_POLL_SECONDS)
        elif witnesses:
            # The stream may have ended because the child exited while a
            # descendant kept stdout open. The leader is already reaped here,
            # so the marker-backed witness is the only safe group authority.
            if expected_marker is None:
                ended = _end_group_with_evidence(proc, witnesses, **sync_kwargs)
            else:
                ended = _end_group_with_evidence(
                    proc,
                    witnesses,
                    expected_marker=expected_marker,
                    **sync_kwargs,
                )
            if ended == "killed-witnessed":
                # A member SIGKILL reached still answers the group probe until
                # it is reaped, so absence is read after a bounded wait rather
                # than at the instant of the signal.
                with move_on_after(grace):
                    while _group_has_members(proc.pid):
                        await asyncio.sleep(_GROUP_EXIT_POLL_SECONDS)
        swept = True
    finally:
        # Synchronous, so a second cancellation cannot interpose, and keyed on
        # the same membership evidence as the pass it is backing up rather than
        # on anything about the direct child.
        if not swept:
            if expected_marker is None:
                _end_group_with_evidence(proc, witnesses, **sync_kwargs)
            else:
                _end_group_with_evidence(
                    proc,
                    witnesses,
                    expected_marker=expected_marker,
                    **sync_kwargs,
                )
    if (
        not witnesses
        and getattr(proc, "returncode", None) is not None
        and _close_group_launch(proc)
    ):
        # No member could be signalled, so nothing has ended the group's sentinel, which
        # leaves only when its lifeline closes. Close it here and give it a moment to go, so
        # the group is read as it would be with no sentinel in it.
        with move_on_after(min(grace, _SENTINEL_EXIT_SECONDS)):
            await _wait_group_empty(proc.pid)
    return _group_cleanup_outcome(proc, spawned)


def _consume_future_outcome(future: asyncio.Future) -> None:
    """Retrieve a late outcome so an abandoned future is not logged as unretrieved."""
    if not future.cancelled():
        future.exception()


def _capture_cli_cleanup_witnesses(
    proc: Any, spawned: SpawnedProcess
) -> asyncio.Future[tuple[tuple[int, float], ...]]:
    """Collect spawn-bound identities without occupying the loop's executor."""
    result: Future[tuple[tuple[int, float], ...]] = Future()

    def collect() -> None:
        if not result.set_running_or_notify_cancel():
            return
        try:
            witnesses = _witnesses_for_spawn(proc, spawned)
        except BaseException as exc:
            result.set_exception(exc)
        else:
            result.set_result(witnesses)

    # A walk that misses the cutoff may still be in a process-table read.
    # It has no signalling authority and does not need to delay shutdown.
    Thread(target=collect, name="cli-cleanup-witnesses", daemon=True).start()
    return asyncio.wrap_future(result)


@dataclass
class _BoundedCleanupResult:
    witnesses: tuple[tuple[int, float], ...] = ()
    outcome: _ChildGroupCleanup = _ChildGroupCleanup.UNCONFIRMED
    cancellation: asyncio.CancelledError | None = None
    error: BaseException | None = None
    drain_incomplete: bool = False


async def _bounded_cli_cleanup(
    proc: Any,
    spawned: SpawnedProcess | None,
    *,
    helpers: tuple[tuple[str, asyncio.Task | None], ...] = (),
    stderr_task: asyncio.Task | None = None,
    drain_stderr: bool = False,
    after_stderr_drain: Callable[[bool], None] | None = None,
    grace: float = 5.0,
) -> _BoundedCleanupResult:
    """Own cooperative teardown under one budget and fence late signals.

    The deadline bounds asynchronous waits, not synchronous identity checks or
    an already-running signal syscall. Only spawn-bound witnesses authorize the
    final synchronous backstop; no fresh scan is used on the cutoff path. The
    spawn-bound witness walk runs off the event loop and can use the group
    cleanup budget up to the grace period reserved for termination.
    ``spawned`` is None when no identity could be read for the child; there is
    then no group authority, and only the direct child is signalled.
    """
    result = _BoundedCleanupResult()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 3 * grace + 1.0
    group_deadline = deadline - 1.0  # diagnostic and collective join reservations
    gate = SignalGate()
    cancellations = 0

    async def wait_until(tasks: set[asyncio.Future], until: float) -> None:
        nonlocal cancellations
        while tasks and cancellations < 2:
            remaining = max(0.0, until - loop.time())
            if not remaining:
                return
            try:
                done, _ = await asyncio.wait(tasks, timeout=remaining)
            except asyncio.CancelledError as exc:
                cancellations += 1
                if result.cancellation is None:
                    result.cancellation = exc
                continue
            tasks.difference_update(done)
            if not done:
                return

    witness_error = None
    witness_unconfirmed = False
    witnesses: tuple[tuple[int, float], ...] = ()
    capture: asyncio.Future | None = None
    try:
        if spawned is not None:
            # Reserve time to act on the identities. An inherited AnyIO deadline
            # does not interrupt the wait, and wait_until records direct cancels.
            capture = _capture_cli_cleanup_witnesses(proc, spawned)
            with CancelScope(shield=True):
                await wait_until({capture}, group_deadline - grace)
            if capture.done():
                witnesses = capture.result()
            else:
                # A walk that outlives its budget yields no group authority; its late
                # result is discarded rather than trusted after the fact.
                witness_unconfirmed = True
                capture.add_done_callback(_consume_future_outcome)
                log.warning("CLI cleanup witness capture exceeded its budget (pid %s)", proc.pid)
    except BaseException as exc:
        # No group authority can be derived after a failed observation, but the
        # direct child and helper tasks still need bounded, gated cleanup.
        witness_error = exc
        witnesses = ()
        result.error = exc
        if isinstance(exc, asyncio.CancelledError) and result.cancellation is None:
            result.cancellation = exc
        if capture is not None and not capture.done():
            capture.add_done_callback(_consume_future_outcome)
        log.warning("CLI cleanup witness capture failed (%s)", type(exc).__name__)
    result.witnesses = witnesses
    log.debug("CLI cleanup starting (pid %s, frozen witnesses: %s)", proc.pid, witnesses)
    group = None
    group_coro = None
    try:
        if grace == 5.0:
            group_coro = end_child_group(
                proc, spawned=spawned, witnesses=witnesses, signal_gate=gate
            )
        else:
            group_coro = end_child_group(
                proc, grace=grace, spawned=spawned, witnesses=witnesses, signal_gate=gate
            )
        group = asyncio.create_task(group_coro)
    except BaseException as exc:
        if result.error is None:
            result.error = exc
        else:
            log.warning("CLI group cleanup task creation failed (%s)", type(exc).__name__)
        if isinstance(exc, asyncio.CancelledError) and result.cancellation is None:
            result.cancellation = exc
        if group_coro is not None:
            group_coro.close()
    cancellations = max(cancellations, int(result.cancellation is not None))

    # A shield prevents the inherited AnyIO deadline from repeatedly cancelling
    # this cleanup. Direct Task.cancel still reaches wait_until and is recorded.
    with CancelScope(shield=True):
        if group is not None:
            await wait_until({group}, group_deadline)
        if group is not None and group.done() and cancellations < 2:
            try:
                result.outcome = group.result()
            except BaseException as exc:
                if result.error is None:
                    result.error = exc
                else:
                    log.warning("CLI group cleanup failed (%s)", type(exc).__name__)
                if isinstance(exc, asyncio.CancelledError) and result.cancellation is None:
                    result.cancellation = exc
        else:
            # The backstop and the worker share one gate. Once released, a
            # resistant worker cannot later signal a recycled group or child.
            try:
                _end_group_with_evidence(proc, witnesses, signal_gate=gate)
            except BaseException as exc:
                if isinstance(exc, asyncio.CancelledError) and result.cancellation is None:
                    result.cancellation = exc
                if result.error is None:
                    result.error = exc
                else:
                    log.warning("CLI synchronous cleanup backstop raised %s", type(exc).__name__)
        gate.release()
        if group is not None and not group.done():
            group.cancel()
            _retain_cli_task(group, None)
            log.warning("CLI group cleanup task remains owned after cutoff (pid %s)", proc.pid)
        elif group is not None and cancellations >= 2:
            # Consume its result even though repeated cancellation is unconfirmed.
            with contextlib.suppress(BaseException):
                group.result()

        if drain_stderr and stderr_task is not None and cancellations < 2:
            await wait_until(
                {stderr_task}, min(deadline - 0.5, loop.time() + _ABANDONED_STDERR_DRAIN_TIMEOUT)
            )
            result.drain_incomplete = not stderr_task.done()
        elif drain_stderr:
            result.drain_incomplete = True

        if after_stderr_drain is not None:
            try:
                after_stderr_drain(result.drain_incomplete)
            except BaseException as exc:
                if isinstance(exc, asyncio.CancelledError):
                    cancellations += 1
                    if result.cancellation is None:
                        result.cancellation = exc
                if result.error is None:
                    result.error = exc
                else:
                    log.warning("CLI abandoned diagnostic failed (%s)", type(exc).__name__)

        outstanding = {task for _, task in helpers if task is not None and not task.done()}
        for task in outstanding:
            task.cancel()
        await wait_until(set(outstanding), min(deadline, loop.time() + 0.5))
        for name, task in helpers:
            if task is None:
                continue
            if not task.done():
                _retain_cli_task(task, None)
                log.warning("CLI %s helper remains owned after cutoff (pid %s)", name, proc.pid)
            elif not task.cancelled():
                task.exception()
    # The group has been dealt with, so the sentinel's lifeline goes whatever the outcome: a
    # sentinel the signal did not reach then ends by itself.
    _close_group_launch(proc)
    if cancellations >= 2 or witness_error is not None or witness_unconfirmed:
        result.outcome = _ChildGroupCleanup.UNCONFIRMED
    if result.outcome is _ChildGroupCleanup.CONFIRMED_EMPTY:
        log.debug(
            "CLI cleanup finished (pid %s, outcome %s, frozen witnesses: %s)",
            proc.pid,
            result.outcome.value,
            result.witnesses,
        )
    # The caller logs the unconfirmed outcome once while retaining the lease.
    return result


def _finish_bounded_lease(lease: Any, cleanup: _BoundedCleanupResult | None) -> _ChildGroupCleanup:
    outcome = cleanup.outcome if cleanup is not None else _ChildGroupCleanup.UNCONFIRMED
    _finish_child_lease(
        lease, outcome, witnesses=cleanup.witnesses if cleanup is not None else None
    )
    return outcome


def _raise_bounded_cleanup_result(
    cleanup: _BoundedCleanupResult | None,
    cleanup_error: BaseException | None,
    primary: BaseException | None,
    outcome: _ChildGroupCleanup,
    admission: _CliWorkerAdmission | None,
    *,
    label: str,
) -> None:
    secondary = cleanup_error or (cleanup.error if cleanup is not None else None)
    if secondary is not None:
        log.warning("%s raised %s", label, type(secondary).__name__)
    if cleanup is not None and cleanup.cancellation is not None:
        raise cleanup.cancellation
    if isinstance(cleanup_error, asyncio.CancelledError):
        raise cleanup_error
    if primary is not None and not isinstance(primary, GeneratorExit):
        raise primary.with_traceback(primary.__traceback__)
    if secondary is not None:
        raise secondary
    if outcome is not _ChildGroupCleanup.CONFIRMED_EMPTY and admission is not None:
        raise ProviderTeardownError("CLI child group cleanup remains unconfirmed")
    if primary is not None:
        raise primary.with_traceback(primary.__traceback__)


# How long the stream keeps draining after the CLI child itself has exited.
# Real trailing output arrives within moments of exit; what arrives after this
# window is an orphaned descendant holding the inherited pipe open, and waiting
# on it converts a finished leg into an unbounded wall-clock burn.
_POST_EXIT_DRAIN_GRACE = 10.0


def observe_spawned(pid: int, *, expected_marker: str) -> SpawnedProcess:
    """Read pid, group, marker, and start time as one child observation.

    The group read is bracketed by a start-time read before and after,
    required unchanged, since the pid could otherwise be reassigned mid-read
    and the facts would describe a process that never existed. The unguessable
    marker is injected before spawn and closes the earlier window where a pid
    was already reassigned before the first start-time probe. Any failed or
    mismatched read yields ``create_time=None`` ("no identity captured").
    """
    created = observe_process_group_leader(
        pid,
        expected_marker=expected_marker,
    )
    pgid = spawned_pgid(pid)
    if created is not None and pgid != pid:
        created = None
    return SpawnedProcess(
        pid=pid,
        pgid=pgid,
        create_time=created,
        _group_marker=expected_marker if created is not None and pgid == pid else None,
    )


# How long a spawn keeps re-reading a running child whose identity did not read at once. A
# launcher script starts as its interpreter's launcher: `#!/usr/bin/env node` first runs
# /usr/bin/env, which then execs node in the same pid, and macOS discloses no environment for a
# system binary, so until that exec the spawn marker reads as absent. Measured on macOS: about
# 1 ms after the spawn returns, 70 ms under load, once past 2 s. Only a child whose identity
# never reads waits the whole budget, and that child is refused either way.
_SPAWN_OBSERVATION_BUDGET = 10.0


async def _observe_running_child(
    child: asyncio.subprocess.Process, *, expected_marker: str
) -> SpawnedProcess:
    """Repeat :func:`observe_spawned` with short sleeps while *child* runs, until its start
    time reads or :data:`_SPAWN_OBSERVATION_BUDGET` passes.

    Repeating is safe: once this child is reaped a stranger may take its pid, but a stranger
    never carries this child's marker. One that shows a different marker is refused, and one
    whose marker cannot be read is bound only when it is also a child of this process, which
    needs the pid to be reissued to another child of this process before the read.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SPAWN_OBSERVATION_BUDGET
    delay = 0.001
    observed = observe_spawned(child.pid, expected_marker=expected_marker)
    while observed.create_time is None and child.returncode is None and loop.time() < deadline:
        await asyncio.sleep(delay)
        delay = min(delay * 2, 0.05)
        observed = observe_spawned(child.pid, expected_marker=expected_marker)
    return observed


class CLIExitError(RuntimeError):
    """A CLI that exited with a nonzero status: the message is its redacted standard error.

    ``returncode`` is the status, negative for a signal, so a caller can report the failure
    without the message, which can name the account the CLI is signed in to.
    """

    def __init__(self, message: str, returncode: int | None = None) -> None:
        super().__init__(message)
        self.returncode = returncode


def _no_stderr_reason(
    rc: int,
    unavailable: str | None,
    drain_error: str | None,
) -> str:
    """Why a nonzero exit came with no stderr to quote.

    Distinguishes a child that failed silently from a capture that failed to
    read it — the caller acts on those differently, and collapsing them makes
    a broken instrument read like a quiet subprocess. The drain error
    contributes only its exception type, never its message, which can embed
    the bytes being read when it raised.
    """
    exited = f"CLI subprocess exited with code {rc}"
    if drain_error is not None:
        return f"{exited}; reading its stderr failed with {drain_error}, so no output was captured"
    if unavailable is not None:
        return f"{exited} and {unavailable}"
    return f"{exited} and wrote nothing to stderr"


# Enough to carry a CLI's error banner without pasting a whole session into the
# log line; the cap is on what is logged, not on what was captured.
_ABANDONED_STDERR_LOG_CAP = 4096

# Backstop against a wedged reader draining a closed pipe to EOF, not a budget
# for the child to keep talking, so it is shorter than the exit-code path's wait.
_ABANDONED_STDERR_DRAIN_TIMEOUT = 0.5


# A credential reaches a child either from the environment we build for it or
# from its own config, so the log path strips both what we injected and what
# merely looks like a secret.
_SECRET_SHAPE_RE = re.compile(
    r"(?i)\b(?:"
    r"Bearer\s+\S+"
    # To end of line, plus folded continuations: a scheme word ("Bearer x")
    # otherwise ends the match early, and a value wrapped onto an indented
    # continuation line leaves its tail behind.
    r"|(?:Authorization|X-Api-Key|Api-Key)\s*:[^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*"
    r"|(?:sk|rk)-[a-z0-9_-]{8,}"
    r"|(?:ghp|gho|ghu|ghs|github_pat)_[a-z0-9_]{8,}"
    r"|xox[abprs]-[a-z0-9-]{8,}"
    r"|AKIA[0-9A-Z]{12,}"
    r"|eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]+\.[a-z0-9_-]+"
    r")"
)
# A credential inside a connection string is invisible to both the name rule and
# the token shapes. Only the password is replaced, so the host stays diagnostic.
_URL_CREDENTIAL_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s:/?#@]*:)[^\s/?#@]+(@)")
# The same credential passed as a query parameter has no "@" and so is invisible
# to the rule above. Every parameter is matched and the name decides, so this
# reads the name vocabulary above rather than restating it.
_URL_QUERY_PARAM_RE = re.compile(r"([?&])([^=&\s]+)=([^&\s]+)")

# The same credential written as a plain assignment has no "?" either, and may
# be too short or too word-like to have become a candidate. Anchoring to the
# name is what lets these two rules skip the length floor the guesses need.
_ASSIGNMENT_RE = re.compile(r"([\w.\-]+)=([^\s&]+)")
# And the space-separated form, which is how a child echoes its own argv back.
# The value must not itself start with "-", or a bare flag eats the next one.
_FLAG_VALUE_RE = re.compile(r"(--[\w.\-]+)(\s+)([^\s\-][^\s]*)")

# Short values collide with ordinary words, which is the only reason either rule
# below has a floor, so both use the same one. A declared name needs none.
_MIN_REDACTABLE_VALUE_LEN = 8


def _redact_name(name: str) -> bool:
    return _sensitive_env_name(name) or bool(_SECRET_ENV_KEY_RE.search(name))


def _secret_candidates(
    env: Mapping[str, str] | None, declared: Iterable[str] = ()
) -> dict[str, str]:
    """The environment values a log redactor must remove.

    Declared names come first because the operator saying a variable holds a
    secret is authority; the name pattern is only a guess, and it is what let a
    secret named for its purpose rather than its kind through.
    """
    if not env:
        return {}
    named = frozenset(declared)
    return {
        key: value
        for key, value in env.items()
        if isinstance(key, str)
        and isinstance(value, str)
        # Empty would splice "[redacted]" between every character of the log.
        and value
        and (key in named or (len(value) >= _MIN_REDACTABLE_VALUE_LEN and _redact_name(key)))
    }


def _cmd_secret_values(cmd: Iterable[str] | None) -> dict[str, str]:
    """Credentials passed as arguments, which no environment mapping holds.

    A name or a flag is what makes an argument tellable from a path or a
    subcommand, so a credential passed as a bare positional stays outside this:
    nothing distinguishes it from the arguments the message needs to stay
    useful. The environment is the supported channel for one, and it is covered
    whatever the value looks like.

    The anchored text rules already cover an echoed flag; this covers the child
    printing the value alone, where nothing in the text says what it is. Same
    length floor as the environment guesses, for the same reason: the flag name
    is a guess, and a short value is not tellable from an ordinary word.

    A caller that does need a bare positional covered declares the literal value
    to remove, because it is the one that knows which argument is the credential.
    Widening this to guess at positionals is not the extension: it would strip
    the paths and subcommands the failure message exists to carry.
    """
    found: dict[str, str] = {}
    awaiting: str | None = None
    for token in cmd or ():
        if not isinstance(token, str):
            awaiting = None
            continue
        name, sep, value = token.partition("=")
        if sep and _name_reads_as_credential(name):
            if len(value) >= _MIN_REDACTABLE_VALUE_LEN:
                found[name.lstrip("-")] = value
            awaiting = None
        elif awaiting is not None and not token.startswith("-"):
            if len(token) >= _MIN_REDACTABLE_VALUE_LEN:
                found[awaiting] = token
            awaiting = None
        else:
            awaiting = token.lstrip("-") if _name_reads_as_credential(token) else None
    return found


def _declared_secret_values(values: Iterable[str] | None) -> dict[str, str]:
    """Literal values a caller declares secret, keyed for the log redactor.

    For a secret that reaches the child by neither its environment nor a named argument,
    such as a token inside a file the child is handed. Same length floor as the guesses:
    a shorter value could splice the marker through ordinary words.
    """
    return {
        f"declared value {index}": value
        for index, value in enumerate(values or (), start=1)
        if isinstance(value, str) and len(value) >= _MIN_REDACTABLE_VALUE_LEN
    }


def _bounded_env_values(
    env: Mapping[str, str] | None, already_secret: Mapping[str, str]
) -> dict[str, str]:
    """Name-matched values under the floor, replaceable only as whole tokens.

    The name is evidence the value is a credential, so length must not excuse
    it entirely. What length does decide is the replacement: a short value can
    sit inside an ordinary word, so it gets a bounded replacement while longer
    values keep the stronger substring one.
    """
    if not env:
        return {}
    return {
        key: value
        for key, value in env.items()
        if isinstance(key, str)
        and isinstance(value, str)
        and value
        and key not in already_secret
        and len(value) < _MIN_REDACTABLE_VALUE_LEN
        and _redact_name(key)
    }


def _opaque_env_values(
    env: Mapping[str, str] | None, already_secret: Mapping[str, str]
) -> dict[str, str]:
    """Values the log will not echo even though nothing marks them secret.

    A secret can sit in a variable whose name says nothing, so length is the
    only signal left.
    """
    if not env:
        return {}
    return {
        key: value
        for key, value in env.items()
        if isinstance(key, str)
        and isinstance(value, str)
        and key not in already_secret
        and len(value) >= _MIN_REDACTABLE_VALUE_LEN
    }


def _name_reads_as_credential(name: str) -> bool:
    """Whether a parameter, variable or flag name announces that it holds a secret."""
    # Decoded before the test: `p%61ssword` is the same parameter to the server
    # that reads it, and would otherwise carry its value past every rule.
    return _redact_name(unquote(name))


def _redact_query_value(match: re.Match[str]) -> str:
    """Replace a query parameter's value when its name reads as a credential."""
    separator, name, value = match.groups()
    if not _name_reads_as_credential(name):
        return match.group(0)
    return f"{separator}{name}=[redacted]"


def _redact_assignment_value(match: re.Match[str]) -> str:
    """Replace a bare NAME=value pair when the name reads as a credential."""
    name, value = match.groups()
    if not _name_reads_as_credential(name):
        return match.group(0)
    return f"{name}=[redacted]"


def _redact_flag_value(match: re.Match[str]) -> str:
    """Replace the value after a credential-named flag, as echoed argv shows it."""
    flag, gap, value = match.groups()
    if not _name_reads_as_credential(flag):
        return match.group(0)
    return f"{flag}{gap}[redacted]"


def _escape_control_characters(text: str) -> str:
    """Show control bytes rather than let child output forge a log record."""
    return "".join(
        character if character == " " or character.isprintable() else repr(character)[1:-1]
        for character in text
    )


def _redact_secrets_for_log(
    text: str,
    secrets: Mapping[str, str] | None,
    opaque: Mapping[str, str] | None = None,
    bounded: Mapping[str, str] | None = None,
) -> str:
    """Strip credentials out of child output before any of it reaches a log.

    Both arguments are already the sets to remove, not environments to filter:
    one selection site, so the spawn path and the log path cannot drift apart.
    A known secret becomes ``[redacted]`` because naming it adds nothing; an
    unclassified value becomes its variable's name, which keeps the message
    diagnostic without printing what the variable held.
    """
    if not text:
        return text
    replacements: dict[str, str] = {}
    for key, value in (opaque or {}).items():
        if isinstance(value, str) and value:
            replacements[value] = f"[${key}]"
    # Second, so a value in both classes is redacted rather than named.
    for value in (secrets or {}).values():
        if isinstance(value, str) and value:
            replacements[value] = "[redacted]"
    # Longest first, so a value containing another is not left half-revealed.
    for value in sorted(replacements, key=len, reverse=True):
        text = text.replace(value, replacements[value])
    for value in sorted({v for v in (bounded or {}).values() if v}, key=len, reverse=True):
        # Whole token only: a substring pass would splice into ordinary words.
        text = re.sub(rf"(?<!\w){re.escape(value)}(?!\w)", "[redacted]", text)
    text = _URL_CREDENTIAL_RE.sub(r"\1[redacted]\2", text)
    text = _URL_QUERY_PARAM_RE.sub(_redact_query_value, text)
    text = _ASSIGNMENT_RE.sub(_redact_assignment_value, text)
    text = _FLAG_VALUE_RE.sub(_redact_flag_value, text)
    # Escape last: the redaction patterns are written against the real text.
    return _escape_control_characters(_SECRET_SHAPE_RE.sub("[redacted]", text))


def _abandoned_without_output_note(
    captured: str,
    unavailable: str | None,
    drain_error: str | None,
    drain_incomplete: bool = False,
) -> str:
    """What to say about a child abandoned before it produced output; keeps ``_no_stderr_reason``'s three-way split so a broken capture cannot read as a quiet subprocess."""
    if captured:
        clipped = captured[:_ABANDONED_STDERR_LOG_CAP]
        suffix = " [truncated]" if len(captured) > _ABANDONED_STDERR_LOG_CAP else ""
        if drain_incomplete:
            suffix += " [stderr drain did not finish]"
        return f"its stderr said: {clipped}{suffix}"
    if drain_error is not None:
        return f"reading its stderr failed with {drain_error}, so no output was captured"
    if drain_incomplete:
        # An unfinished drain leaves the pipe unread, so silence here is
        # unknown rather than a quiet child.
        return "its stderr could not be drained in time, so whether it wrote anything is unknown"
    if unavailable is not None:
        return unavailable
    return "it wrote nothing to stderr either"


async def ndjson_from_cli(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    stdin: Any = asyncio.subprocess.DEVNULL,
    stdin_data: str | bytes | None = None,
    tail_repair: Callable[[str], dict | None] | None = None,
    on_spawn: Callable[[SpawnedProcess], None | Awaitable[None]] | None = None,
    engine: str | None = None,
    workload: str = DEFAULT_WORKLOAD,
    secret_fill_skip: frozenset[str] = frozenset(),
    auth_env: Iterable[str] | Callable[[Mapping[str, str]], Iterable[str]] | None = frozenset(),
    select_login: Callable[[Mapping[str, str]], Login] | None = None,
    secret_values: Iterable[str] = (),
    on_clean_exit: Callable[[str, str | None], None] | None = None,
    on_input_incomplete: Callable[[str], None] | None = None,
    _prepare_argv: Callable[[dict[str, str]], list[str]] | None = None,
    _stdout_chunk: Callable[[bytes], None] | None = None,
) -> AsyncIterator[dict]:
    """Yield dicts from an NDJSON-emitting CLI subprocess; tail_repair handles
    malformed final chunks. ``stdin_data`` overrides ``stdin`` and is written
    concurrently with the stdout/stderr readers below, then closed so the
    child sees EOF. ``on_spawn`` is awaited (may be a coroutine function)
    before any output is read, and its failure is not swallowed — it
    propagates through the teardown below, which ends the child's group.
    Before the spawn the agent takes a machine-wide slot for ``engine`` and
    ``workload`` (see ``lionhub.providers._subagent_admission``), held until the child's group
    has ended; a caller's ``env`` built for a named subscription account with a
    ``max_concurrent`` also names that account's pool, and those two names are removed
    before the child starts. ``secret_fill_skip`` names variables the configured secret lookup
    must not fill into this child, on top of the routed account key names; empty
    leaves the fill as it is. ``auth_env`` names the variables the provider reads its own
    login from; every other credential-named variable is removed from the child's environment,
    and so from every command the child runs. A callable ``auth_env`` is given the child's
    environment after the secret fill, for a provider whose login names depend on what that
    environment holds. ``select_login`` returns the one login the provider would use, for the
    user's ``child_env`` setting in ``allow-list`` mode (``_apply_child_env``).
    ``secret_values`` are literal values the caller knows to be secret and
    that no environment mapping or named argument holds; they are removed from every message
    this function logs or raises. ``on_clean_exit``, when given, is called once the child has
    exited with status 0 and its output is read, with the child's stderr, credentials removed as
    for any message here, and a note saying why that stderr may be incomplete (``None`` when it was
    read to its end); waiting for the stderr reader takes at most two seconds.
    ``on_input_incomplete``, when given, is called after such an exit and before
    ``on_clean_exit``, with a sentence saying the child closed its input before ``stdin_data``
    was all written, or with one saying how many bytes of it were still in the pipe when the
    child exited. The write waits until every byte is in the child's pipe, and with this
    callback the pipe's read end stays open here until the child has exited, so a child that
    stops reading is seen whether or not what it left unread fits in the pipe. See
    docs/internals/providers.md#cli-subprocess-lifecycle. An internal plain-text consumer can
    accept stdout chunks directly and requires EOF, including after the child exits.
    """
    # An agent lionagi started cannot start another through lionagi, by its shell or by an
    # MCP server it was given; refused here, before any slot is waited for.
    refuse_nested_agent(engine)
    # A request copied with model_copy(update=...) skips validation, and the spawn's own
    # encode error would hold the whole key or value, so the environment is read and
    # checked here, once, and that copy is what the fill and the spawn receive.
    caller_built_env = env is not None
    inherited: frozenset[str] | None = frozenset(os.environ)
    if _prepare_argv is not None and env is None:
        env = dict(os.environ)
    if env is not None:
        env = env_as_the_spawn_encodes_it(env)
        recorded = take_inherited_names(env)
        if caller_built_env:
            inherited = recorded
    # The account pool is read from an environment the caller built for this child, never
    # from this process's own: a name inherited from a shell is no account the caller chose.
    # Read before any slot is waited for, so a malformed one refuses at once.
    account, account_cap = account_admission(env if caller_built_env else None)
    # Every CLI provider spawns through here, so a secret the child must read
    # from its own environment is filled in one place rather than four. Purely
    # additive: with nothing configured this returns ``env`` unchanged, and a
    # lookup that fails leaves the child to fail the way it already failed.
    # One config read for both: re-resolving after the fill's await would let a
    # settings edit in that window hand the child a value the redactor is not
    # told to remove.
    # A name in ``secret_fill_skip`` is never looked up for this child. Only the
    # fill's skip set changes: ``declared`` still holds every configured name, so
    # the redactor covers a value the child inherits under one of them.
    if secret_fill_skip:
        child_env, declared = await fill_declared_secrets_and_names(
            env, account_key_names=_routed_account_key_names() | secret_fill_skip
        )
    else:
        child_env, declared = await fill_declared_secrets_and_names(env)
    child_env, auth_env = _apply_child_env(child_env, inherited, select_login, auth_env, declared)
    # One mapping for both the child and the redactor: with env=None the child
    # reads os.environ at exec, later than any snapshot taken here.
    spawn_env, spawn_marker = prepare_process_group_env(child_env)
    # A child keeps its own provider's login and no other credential the launcher holds: the
    # commands it runs inherit what it holds. A name the secret lookup declares reaches the child
    # only when it is one of those login names, whatever it is called and whether it was filled
    # or inherited; the lookup declares where a value comes from, not which child may hold it.
    # ``auth_env=None`` skips the removal; no provider passes it.
    withheld = _withhold_from_child(spawn_env, auth_env, declared)
    # Every agent lionagi starts carries a depth, so a lionagi it runs refuses to start
    # another (refuse_nested_agent). Set over whatever the environment held: only a
    # LIONAGI_SEAT_PROFILES profile `li agent` launched here is handed 0 (child_agent_depth).
    spawn_env[AGENT_DEPTH_ENV] = str(child_agent_depth())
    # Admission has read them; neither the child nor any command it runs is handed them.
    spawn_env.pop(ACCOUNT_ENV, None)
    spawn_env.pop(ACCOUNT_CAP_ENV, None)
    declared_values = _declared_secret_values(secret_values)
    redaction_env: Mapping[str, str] = {
        **_secret_candidates({**spawn_env, **withheld}, declared),
        **_cmd_secret_values(cmd),
        **declared_values,
    }
    # A withheld value is still one this process holds, so it stays redacted wherever it appears.
    opaque_env: Mapping[str, str] = _opaque_env_values({**spawn_env, **withheld}, redaction_env)
    bounded_env: Mapping[str, str] = _bounded_env_values({**spawn_env, **withheld}, redaction_env)
    kwargs: dict[str, Any] = dict(
        cwd=str(cwd) if cwd else None,
        env=spawn_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    # Encoded before the slot is taken and the child started, so an input that cannot be
    # encoded is refused while nothing has to be given back.
    stdin_payload: bytes | None = None
    if stdin_data is not None:
        kwargs["stdin"] = asyncio.subprocess.PIPE
        stdin_payload = stdin_data.encode() if isinstance(stdin_data, str) else stdin_data
    elif stdin is not _INHERIT_STDIN:
        kwargs["stdin"] = stdin
    # Only a caller told of an incomplete input needs what the child left unread counted.
    keep_input = stdin_payload is not None and on_input_incomplete is not None

    # Admission is synchronous after capacity is acquired, before a task can
    # attempt an OS spawn. A waiter waking after owner close starts no child.
    lease = await admit_subagent(
        engine=engine, workload=workload, account=account, account_cap=account_cap
    )
    try:
        _require_cli_executable(cmd, cwd=cwd, env=spawn_env)
        recorder = _get_cli_worker_recorder()
        admission = recorder.admit() if recorder is not None else None
    except BaseException:
        lease.release()
        raise
    spawn_permitted = asyncio.Event()
    published = _PublishedChild(marker=spawn_marker)

    async def _spawn_and_register() -> tuple[asyncio.subprocess.Process, SpawnedProcess]:
        nonlocal redaction_env, opaque_env, bounded_env
        child = None
        observed = None
        attempted = False
        try:
            # Even an eager task factory cannot start the OS attempt before
            # the task is strongly retained by its admission and local owner.
            await spawn_permitted.wait()
            if _prepare_argv is not None:
                refusal = None
                try:
                    # Rendering can block (a codex launch reads its binary's version with a
                    # subprocess and its digest from the file), so it runs on a worker thread
                    # and the event loop goes on running every other task meanwhile.
                    cmd[:] = await asyncio.to_thread(_prepare_argv, spawn_env)
                except Exception as exc:
                    error_type = type(exc)
                    message = _redact_secrets_for_log(
                        str(exc), redaction_env, opaque_env, bounded_env
                    )
                    refusal_type = _cli_preparation_error_type(error_type)
                    refusal = refusal_type(message)
                if refusal is not None:
                    # Raise outside the handler so the original exception and any
                    # secret-bearing context do not escape on the exception chain.
                    raise refusal
                _require_cli_executable(cmd, cwd=cwd, env=spawn_env)
                redaction_env = {
                    **_secret_candidates({**spawn_env, **withheld}, declared),
                    **_cmd_secret_values(cmd),
                    **declared_values,
                }
                opaque_env = _opaque_env_values({**spawn_env, **withheld}, redaction_env)
                bounded_env = _bounded_env_values({**spawn_env, **withheld}, redaction_env)
            attempted = True
            # Started through the group launcher, so the group keeps a member teardown can
            # read after the CLI itself has exited (GroupLaunch). The pid is the CLI's.
            launch = GroupLaunch(cmd)
            spawn_kwargs = kwargs
            input_pipe: tuple[int, int] | None = None
            if keep_input:
                # A pipe of this process's own, so its read end can stay open here (_KeptInput).
                input_pipe = os.pipe()
                spawn_kwargs = {**kwargs, "stdin": input_pipe[0]}

            def _publish(created: asyncio.subprocess.Process) -> None:
                published.proc = created

            try:
                # Published in the step create returns it, so a caller that unwinds before this
                # task resumes ends the child itself (_end_published_child).
                child = await launch.spawn(on_created=_publish, **spawn_kwargs)
            except BaseException:
                for fd in input_pipe or ():
                    with contextlib.suppress(OSError):
                        os.close(fd)
                raise
            if input_pipe is not None:
                child._lionagi_kept_input = _KeptInput(*input_pipe)
            # The launcher execs in place. Either wait below can let a short-lived
            # CLI be reaped before we bind its group to this spawn.
            observation_error = None
            try:
                observed = observe_spawned(child.pid, expected_marker=spawn_marker)
            except Exception as exc:
                observation_error = exc  # A failed exec still takes precedence.
            if input_pipe is not None:
                child.stdin = await child._lionagi_kept_input.open_writer()
            exec_error = await launch.exec_error()
            if exec_error is not None:
                raise exec_error
            try:
                if observed is None:
                    assert observation_error is not None
                    raise observation_error
                if (lease.slots or admission is not None) and observed.create_time is None:
                    observed = await _observe_running_child(child, expected_marker=spawn_marker)
            except Exception as exc:
                if admission is None:
                    raise
                raise _WorkerSpawnAdmissionError("worker identity observation failed") from exc
            if (lease.slots or admission is not None) and observed.create_time is None:
                if admission is not None:
                    raise _WorkerSpawnAdmissionError("worker start time could not be observed")
                # A child already collected holds nothing a start time would protect, so
                # its own exit status and output reach the caller; any process it left
                # has no group identity on record and is not counted against the cap.
                if child.returncode is None:
                    from lionagi._provider_errors import SubagentAdmissionRefusedError

                    raise SubagentAdmissionRefusedError(
                        "subagent admission refused: the agent's start time could not be read"
                    )
            lease.record_child(observed.pid, observed.create_time)
            if admission is not None:
                await admission.record(_worker_spawn_identity(observed))
            return child, observed
        except BaseException as exc:
            spawn_error = exc
        # The handler is closed before cleanup awaits, so the failure is not the
        # exception under handling while the child's group is being ended.
        cleanup = None
        cleanup_error = None
        outcome = _ChildGroupCleanup.UNCONFIRMED
        try:
            if not attempted:
                lease.release()
            elif child is None:
                # An exception with no handle can occur after OS launch.
                # Without positive provenance it proves no group absence.
                _finish_child_lease(lease, _ChildGroupCleanup.UNCONFIRMED, launch_outcome=True)
            elif published.ended:
                # The caller's unwind signalled the child alone. When the group's identity was
                # read before the failure, the rest of the group goes by it before the slot is
                # settled; without one there is nothing more this path can signal.
                try:
                    witnesses = (
                        _witnesses_for_spawn(child, observed) if observed is not None else ()
                    )
                    if witnesses:
                        _end_group_with_evidence(child, witnesses)
                    outcome = await _settle_published_child(child, observed)
                finally:
                    _finish_child_lease(lease, outcome)
            else:
                # Shielded from this task's own cancellation and bounded by one
                # budget, so a cancelled launch still ends the child's group.
                try:
                    cleanup = await _bounded_cli_cleanup(child, observed)
                except BaseException as exc:
                    cleanup_error = exc
                if cleanup_error is not None or (cleanup is not None and cleanup.error is not None):
                    log.warning("failed worker admission cleanup remains unconfirmed")
                outcome = _finish_bounded_lease(lease, cleanup)
        finally:
            if admission is not None:
                admission.finish()
        _raise_bounded_cleanup_result(
            cleanup,
            cleanup_error,
            spawn_error,
            outcome,
            admission,
            label="worker admission cleanup",
        )
        raise spawn_error

    spawn_coro = _spawn_and_register()
    try:
        spawn = asyncio.ensure_future(spawn_coro)
    except BaseException:
        spawn_coro.close()
        lease.release()
        if admission is not None:
            admission.finish()
        raise
    _retain_cli_task(spawn, admission)
    spawn_permitted.set()
    try:
        proc, spawned = await shield_quietly(spawn)
    except BaseException:

        def _end_late_spawn(task: asyncio.Future) -> None:
            # A failed attempt owns its cleanup/lease/token in its own finally.
            if task.cancelled() or task.exception() is not None:
                return
            start_gate = asyncio.Event()
            entered = asyncio.Event()

            def settle_without_body() -> None:
                # Construction failure or cancellation before the first step
                # still owns the returned child and its unreleased capacity.
                outcome = _ChildGroupCleanup.UNCONFIRMED
                try:
                    outcome = _kill_abandoned_spawn(task)
                except BaseException:
                    log.warning("synchronous abandoned-child cleanup remains unconfirmed")
                try:
                    _finish_child_lease(lease, outcome)
                finally:
                    if admission is not None:
                        admission.finish()

            def cleanup_settled(done: asyncio.Future) -> None:
                try:
                    if not entered.is_set():
                        try:
                            cleanup_coro.close()
                        finally:
                            settle_without_body()
                    elif admission is not None:
                        admission.finish()
                except BaseException:
                    log.warning("could not finalize abandoned CLI cleanup ownership")

            cleanup_coro = _cleanup_abandoned_spawn(
                task, lease, admission, start_gate=start_gate, entered=entered
            )
            cleanup = None
            try:
                cleanup = asyncio.ensure_future(cleanup_coro)
                # Finalization precedes callbacks that clear owner task counts.
                cleanup.add_done_callback(cleanup_settled)
                _retain_cli_task(cleanup, admission)
            except BaseException:
                log.warning("could not construct or retain abandoned CLI cleanup")
                if cleanup is None:
                    try:
                        cleanup_coro.close()
                    except BaseException:
                        log.warning("could not close unstarted CLI cleanup")
                    try:
                        settle_without_body()
                    except BaseException:
                        log.warning("could not finalize abandoned CLI cleanup ownership")
            finally:
                # Even an eager task factory must suspend before cleanup work
                # until both strong task retention and finalization are bound.
                start_gate.set()

        if spawn.done():
            _end_late_spawn(spawn)
        else:
            # Create has returned and the spawn task is still waiting: end the child here, in
            # this frame, so the end does not depend on the loop running the callback below.
            # Before create returns there is no child to end, and the callback stays the end.
            try:
                _end_published_child(published)
            except BaseException:
                log.warning("could not end a CLI child whose caller unwound during its spawn")
            spawn.add_done_callback(_end_late_spawn)
        raise
    if admission is not None:
        admission.finish()
    try:
        # Durable registration has completed. The run observer receives the
        # live handle privately; the public callback keeps its identity-only
        # contract. Their existing order still precedes all transport I/O.
        observers = (
            (_RUN_CLI_SPAWN_OBSERVER.get(), (proc, spawned)),
            (on_spawn, (spawned,)),
        )
        for observer, args in observers:
            if observer is not None:
                await maybe_await(observer(*args))

        if proc.stdout is None:
            raise RuntimeError("Failed to capture stdout from subprocess")
    except BaseException as exc:
        observer_error = exc
    else:
        observer_error = None
    if observer_error is not None:
        log.warning("CLI spawn observer failed (%s)", type(observer_error).__name__)
        cleanup = None
        cleanup_error = None
        try:
            cleanup = await _bounded_cli_cleanup(proc, spawned)
        except BaseException as exc:
            cleanup_error = exc
        outcome = _finish_bounded_lease(lease, cleanup)
        _raise_bounded_cleanup_result(
            cleanup, cleanup_error, observer_error, outcome, admission, label="CLI callback cleanup"
        )

    decoder = codecs.getincrementaldecoder("utf-8")()
    json_decoder = json.JSONDecoder()
    buffer: str = ""

    # Bounded stderr drain — without this a stderr-heavy session deadlocks
    # when the OS pipe buffer fills before stdout EOF.
    stderr_cap = 256 * 1024
    stderr_chunks: list[bytes] = []
    stderr_total = 0
    # Why the drain records how it ended: an empty `stderr_chunks` is produced
    # by a child that said nothing, by a child whose stderr was never opened,
    # and by a drain that raised — and the caller below turns emptiness into
    # the message a human reads. Without this the three arrive as one.
    stderr_unavailable: str | None = None
    stderr_drain_error: str | None = None

    async def _drain_stderr() -> None:
        nonlocal stderr_total, stderr_unavailable, stderr_drain_error
        if proc.stderr is None:
            stderr_unavailable = "its stderr was never opened"
            return
        try:
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                remaining = stderr_cap - stderr_total
                if remaining > 0:
                    take = chunk[:remaining]
                    stderr_chunks.append(take)
                    stderr_total += len(take)
        except Exception as exc:
            # Type only. The exception's message can embed the bytes it was
            # reading, and this string is going into an error a caller may
            # store or send on.
            stderr_drain_error = type(exc).__name__
            log.debug("stderr drain ended: %s", exc)

    stderr_task = asyncio.create_task(_drain_stderr())

    def captured_stderr() -> str:
        """The child's stderr as anything outside this process may see it."""
        # Both the non-zero-exit error and the abandoned-child warning surface
        # these same bytes, so they are redacted here rather than at each.
        return _redact_secrets_for_log(
            b"".join(stderr_chunks).decode(errors="replace").strip(),
            redaction_env,
            opaque_env,
            bounded_env,
        )

    # Why the write of ``stdin_data`` ended before all of it was written, or None.
    stdin_unwritten: str | None = None

    async def _write_stdin(payload: bytes) -> None:
        nonlocal stdin_unwritten
        if proc.stdin is None:
            return
        try:
            # With no high-water mark, drain() returns only once every byte is in the child's
            # pipe. Under the default mark a remainder below it stays in this process's buffer,
            # drain() returns, and the bytes a child that closed its input never gets are lost
            # without an error: a 72,000-byte prompt to a child that read 1,000 bytes drained
            # cleanly that way.
            with contextlib.suppress(AttributeError):
                proc.stdin.transport.set_write_buffer_limits(high=0)
            proc.stdin.write(payload)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            # The child exited or closed its end before consuming everything;
            # its exit status is the real signal, so don't mask it here. A clean exit
            # says nothing of it, so it is kept for on_input_incomplete.
            stdin_unwritten = type(exc).__name__
            log.debug("stdin write ended early: %s", exc)
        except Exception as exc:  # noqa: BLE001
            stdin_unwritten = type(exc).__name__
            log.debug("stdin write failed: %s", exc)
        finally:
            # Without this close the child waits for an EOF that never comes.
            with contextlib.suppress(Exception):
                proc.stdin.close()

    stdin_task: asyncio.Task | None = None
    if stdin_payload is not None:
        stdin_task = asyncio.create_task(_write_stdin(stdin_payload))

    # Guards against orphan-held pipes leaving stdout open forever; see
    # docs/internals/providers.md#cli-subprocess-lifecycle.
    async def _await_child_exit() -> int:
        # wait() alone can block on an orphan-held pipe on newer Pythons, so it
        # races a returncode poll; wait()'s result wins when it completes, since
        # it's the canonical exit code (and the only one a test double carries).
        wait_task = asyncio.create_task(proc.wait())
        try:
            while proc.returncode is None and not wait_task.done():
                await asyncio.wait({wait_task}, timeout=0.05)
            if not wait_task.done():
                await asyncio.wait({wait_task}, timeout=0.05)
            if wait_task.done():
                return wait_task.result()
            return proc.returncode
        finally:
            if not wait_task.done():
                wait_task.cancel()
                try:
                    await wait_task
                except (asyncio.CancelledError, Exception):  # noqa: S110, BLE001
                    pass

    exit_task = asyncio.create_task(_await_child_exit())
    read_task: asyncio.Task | None = None
    child_exited = False

    async def _read_next() -> bytes:
        nonlocal read_task, child_exited
        read_task = asyncio.create_task(proc.stdout.read(4096))
        if not child_exited:
            await asyncio.wait({read_task, exit_task}, return_when=asyncio.FIRST_COMPLETED)
            child_exited = exit_task.done()
        if child_exited and not read_task.done():
            # Grace is per read, not a shared deadline, so buffered output
            # survives a slow consumer; only a read producing nothing for the
            # whole grace ends the stream.
            try:
                return await asyncio.wait_for(read_task, _POST_EXIT_DRAIN_GRACE)
            except TimeoutError:
                if _stdout_chunk is not None:
                    raise RuntimeError("CLI stdout did not reach EOF") from None
                log.warning(
                    "CLI child (pid %s) exited but stdout stayed open — orphaned "
                    "descendants hold the pipe; ending the stream after %.0fs grace",
                    proc.pid,
                    _POST_EXIT_DRAIN_GRACE,
                )
                return b""
        return await read_task

    # Set before each yield, never after: GeneratorExit lands at the yield, so a
    # later assignment never runs and a child that spoke reads as one that did not.
    produced_output = False
    # Whether the exit-code path below already quoted stderr to the caller, so
    # the teardown does not repeat it into the log.
    stderr_already_surfaced = False

    try:
        while True:
            chunk = await _read_next()
            if not chunk:
                break

            if _stdout_chunk is not None:
                produced_output = True
                _stdout_chunk(chunk)
                continue

            buffer += decoder.decode(chunk)

            while buffer:
                buffer = buffer.lstrip()
                if not buffer:
                    break
                try:
                    obj, idx = json_decoder.raw_decode(buffer)
                    produced_output = True
                    yield obj
                    buffer = buffer[idx:]
                except json.JSONDecodeError:
                    break

        buffer += decoder.decode(b"", final=True)
        buffer = buffer.strip()
        if buffer:
            try:
                obj, idx = json_decoder.raw_decode(buffer)
                produced_output = True
                yield obj
            except json.JSONDecodeError:
                if tail_repair is not None:
                    try:
                        repaired = tail_repair(buffer)
                        if repaired is not None:
                            produced_output = True
                            yield repaired
                            log.warning("Repaired malformed JSON fragment at stream end")
                        else:
                            log.error("Skipped unrecoverable JSON tail: %.120s...", buffer)
                    except Exception:  # noqa: BLE001
                        log.error("Skipped unrecoverable JSON tail: %.120s...", buffer)
                else:
                    log.error("Skipped unrecoverable JSON tail: %.120s...", buffer)

        # Same pipe-gating hazard as above: proc.wait() here would block on the
        # orphans' copy of the pipe after a grace-bounded end of stream.
        rc = await shield_quietly(exit_task)
        if rc != 0:
            drain_truncated = False
            try:
                await asyncio.wait_for(shield_quietly(stderr_task), timeout=2.0)
            except TimeoutError:
                drain_truncated = True
            except asyncio.CancelledError:
                raise
            err = captured_stderr()
            # Emptiness decided on what was captured, before the drain note is
            # appended, so a truncated drain that captured nothing still gets
            # a message instead of the note masquerading as output.
            if not err:
                err = _no_stderr_reason(rc, stderr_unavailable, stderr_drain_error)
            if drain_truncated:
                err += " [stderr drain timed out]"
            stderr_already_surfaced = True
            raise CLIExitError(err, rc)
        if on_input_incomplete is not None and stdin_task is not None:
            kept = getattr(proc, "_lionagi_kept_input", None)
            # Counted before the read end closes: what the CLI left in the pipe when it exited.
            left = kept.unread() if isinstance(kept, _KeptInput) else None
            if isinstance(kept, _KeptInput):
                kept.close_read_end()
            # The CLI has exited and this process no longer holds the read end, so the write
            # ends at once.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(shield_quietly(stdin_task), timeout=2.0)
            if stdin_unwritten is None and not stdin_task.done():
                # Another process holds the pipe's read end (a child the CLI started) and
                # reads nothing, so the rest of the prompt is still waiting to go in.
                stdin_unwritten = "the write was still waiting 2 s after the CLI exited"
            if stdin_unwritten is not None:
                on_input_incomplete(
                    f"The CLI closed its input before the whole {len(stdin_payload):,}-byte "
                    f"prompt was written to it ({stdin_unwritten}), so it did not receive the "
                    "whole prompt."
                )
            elif left:
                # The whole prompt fit in the pipe, so the write finished although the CLI
                # stopped reading.
                on_input_incomplete(
                    f"The CLI exited before it read the whole {len(stdin_payload):,}-byte "
                    f"prompt ({left:,} bytes were still in its input), so it did not receive "
                    "the whole prompt."
                )
        if on_clean_exit is not None:
            unread: str | None = None
            try:
                await asyncio.wait_for(shield_quietly(stderr_task), timeout=2.0)
            except TimeoutError:
                unread = "its stderr drain did not finish"
            except asyncio.CancelledError:
                raise
            if stderr_drain_error is not None:
                unread = f"reading its stderr failed with {stderr_drain_error}"
            elif stderr_unavailable is not None:
                unread = stderr_unavailable
            on_clean_exit(captured_stderr(), unread)

    except BaseException as exc:
        primary_error = exc
    else:
        primary_error = None

    # Exit the handler before awaiting: an active cancellation exception can
    # otherwise make an enclosing AnyIO deadline consume a later direct cancel.
    abandoned_silently = (
        primary_error is not None and not produced_output and not stderr_already_surfaced
    )
    if primary_error is not None:
        log.debug("CLI stream cleanup follows %s", type(primary_error).__name__)
    diagnostic_attempted = False

    def report_abandoned(drain_incomplete: bool) -> None:
        nonlocal diagnostic_attempted
        diagnostic_attempted = True
        log.warning(
            "CLI subprocess produced no output before it was abandoned; %s",
            _abandoned_without_output_note(
                captured_stderr(), stderr_unavailable, stderr_drain_error, drain_incomplete
            ),
        )

    cleanup = None
    cleanup_error = None
    try:
        cleanup = await _bounded_cli_cleanup(
            proc,
            spawned,
            helpers=(
                ("stderr", stderr_task),
                ("stdin", stdin_task),
                ("exit", exit_task),
                ("stdout", read_task),
            ),
            stderr_task=stderr_task,
            drain_stderr=abandoned_silently,
            after_stderr_drain=report_abandoned if abandoned_silently else None,
        )
    except BaseException as exc:
        cleanup_error = exc
    outcome = _finish_bounded_lease(lease, cleanup)
    if abandoned_silently and not diagnostic_attempted:
        try:
            report_abandoned(cleanup is None or cleanup.drain_incomplete)
        except BaseException as exc:
            if cleanup_error is not None:
                log.warning("CLI abandoned diagnostic failed (%s)", type(exc).__name__)
                if isinstance(exc, asyncio.CancelledError):
                    log.warning("CLI child group teardown raised %s", type(cleanup_error).__name__)
            if cleanup_error is None or isinstance(exc, asyncio.CancelledError):
                cleanup_error = exc
    _raise_bounded_cleanup_result(
        cleanup, cleanup_error, primary_error, outcome, admission, label="CLI child group teardown"
    )


def _resolve_cli_path(path: Path, field_name: str) -> Path:
    """Resolve without retaining the path; refuse with ValueError, OSError, or RuntimeError."""
    failure = None
    try:
        resolved = _resolve_allow_missing(path)
    except (ValueError, OSError, RuntimeError) as exc:
        failure = _path_error_category(exc)
    if failure is not None:
        raise failure(f"{field_name} cannot be resolved") from None
    return resolved


def resolve_cli_workspace(repo: Path | None, workspace: str | None) -> Path:
    if repo is None:
        repo = Path.cwd()
    # Fail here, before any caller spawns into a nonexistent cwd — every
    # CLI-backed provider's spawn path shares this helper.
    inspection_failure = None
    try:
        is_directory = repo.is_dir()
    except (ValueError, OSError, RuntimeError) as exc:
        inspection_failure = _path_error_category(exc)
    if inspection_failure is not None:
        raise inspection_failure("cwd cannot be inspected") from None
    if not is_directory:
        raise ValueError("cwd does not exist or is not a directory")
    if not workspace:
        return repo

    ws_path = Path(workspace)

    if ws_path.is_absolute():
        raise ValueError("Workspace path must be relative, got absolute path")

    if has_traversal(ws_path):
        raise ValueError("Directory traversal detected in workspace path")

    failure = None
    try:
        _resolve_allow_missing(repo / ws_path)
        resolved = contain_and_resolve(ws_path, repo)
    except (ValueError, OSError, RuntimeError) as exc:
        failure = _path_error_category(exc)
    if failure is not None:
        raise failure("Workspace path cannot be resolved within repository bounds") from None
    return resolved


def message_entries(messages: Any) -> list[Mapping]:
    """The entries of ``messages``, refused unless each is a mapping with a role and content.

    The prompt is read off each entry's ``role`` and ``content``, so any other shape
    would raise a bare TypeError or KeyError out of a validator. A ValueError is
    reported by pydantic as a validation error instead.
    """
    if isinstance(messages, str | bytes | Mapping) or not isinstance(messages, Iterable):
        raise ValueError(
            "messages must be a list of mappings with role and content, "
            f"got {type(messages).__name__}"
        )
    entries = list(messages)
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise ValueError(
                f"messages[{index}] must be a mapping with role and content, "
                f"got {type(entry).__name__}"
            )
        missing = [key for key in ("role", "content") if key not in entry]
        if missing:
            raise ValueError(f"messages[{index}] has no {' or '.join(missing)}")
    return entries


def validate_message_prompt(data: dict) -> dict:
    """Derive prompt/system_prompt from messages when prompt is unset (shared by Gemini, Pi, Codex request models)."""
    redact_runtime_fields_in_place(data)
    if not isinstance(data, Mapping):
        # Pydantic reports input that is not a mapping as a model_type error.
        return data
    if not isinstance(data, MutableMapping):
        # A read-only mapping cannot take the derived fields, so they go on a copy.
        # Redaction above has already refused one that carries env or on_spawn.
        data = dict(data)
    from lionagi import ln

    if data.get("prompt"):
        return data

    # An empty one-shot iterable is truthy until it is read, so emptiness is
    # checked again on the entries.
    if not (msg := data.get("messages")) or not (entries := message_entries(msg)):
        raise ValueError("messages or prompt required")

    prompts = []
    for message in entries:
        if message["role"] != "system":
            content = message["content"]
            if isinstance(content, dict | list):
                prompts.append(ln.json_dumps(content))
            else:
                prompts.append(content)
        elif message["role"] == "system" and not data.get("system_prompt"):
            data["system_prompt"] = message["content"]

    data["prompt"] = "\n".join(prompts)
    return data


def build_declarative_cli_args(model_instance: Any) -> list[str]:
    flagged: list[tuple[int, dict, Any]] = []
    for field_name, field_info in type(model_instance).model_fields.items():
        extra = field_info.json_schema_extra
        if not extra or "cli_flag" not in extra:
            continue
        val = getattr(model_instance, field_name)
        if val is None:
            continue
        if isinstance(val, list):
            separator = extra.get("cli_list_separator")
            if separator is not None:
                val = separator.join(val)
            elif not val:
                continue
        if val is False and extra.get("cli_kind") != "bool_pair":
            continue
        flagged.append((extra["cli_order"], extra, val))

    flagged.sort(key=lambda x: x[0])

    args: list[str] = []
    for _, extra, val in flagged:
        flag = extra["cli_flag"]
        kind = extra.get("cli_kind", "value")

        if kind == "bool":
            if val:
                args.append(flag)

        elif kind == "bool_pair":
            if val is True:
                args.append(flag)
            elif val is False and extra.get("cli_neg_flag"):
                args.append(extra["cli_neg_flag"])

        elif kind == "list_args":
            args.append(flag)
            args.extend(str(v) for v in val)

        elif kind == "json_value":
            serialized = json.dumps(val) if isinstance(val, dict | list) else str(val)
            args.extend([flag, serialized])

        elif kind == "repeat":
            for v in val:
                args.extend([flag, str(v)])

        else:  # "value"
            args.extend([flag, str(val)])

    return args


def cli_fallback_bin_dirs() -> tuple[Path, ...]:
    """Dirs probed, in order, when PATH lookup fails. Detached servers (MCP
    bridges, launchd jobs) inherit their launcher's PATH, which routinely
    lacks the per-user install dirs the CLIs actually live in; PATH still wins
    when it resolves, so a user's explicit override is never shadowed.
    Computed at call time: ``Path.home()`` follows the live environment."""
    return (
        Path.home() / ".local" / "bin",
        Path("/usr/local/bin"),
        Path("/opt/homebrew/bin"),
    )


def discover_cli(binary: str) -> tuple[bool, str | None]:
    """Return (available, resolved_path) for a CLI binary, from PATH first, then cli_fallback_bin_dirs()."""
    candidate = shutil.which(binary) or binary
    if shutil.which(candidate):
        return True, candidate
    for bin_dir in cli_fallback_bin_dirs():
        fallback = bin_dir / binary
        if fallback.is_file() and os.access(fallback, os.X_OK):
            return True, str(fallback)
    return False, None


def make_cli_flag(
    flag: str,
    order: int,
    kind: str = "value",
    *,
    neg_flag: str | None = None,
) -> dict[str, Any]:
    """Build a json_schema_extra dict describing a declarative CLI flag (see build_declarative_cli_args)."""
    d: dict[str, Any] = {"cli_flag": flag, "cli_order": order, "cli_kind": kind}
    if neg_flag:
        d["cli_neg_flag"] = neg_flag
    return d


class _CliFieldOptions(_TypedDict):
    json_schema_extra: dict[str, Any]
    description: _NotRequired[str]


def _cli_field_options(
    flag: str,
    order: int,
    kind: str = "value",
    *,
    description: str | None = None,
    neg_flag: str | None = None,
) -> _CliFieldOptions:
    options: _CliFieldOptions = {
        "json_schema_extra": make_cli_flag(flag, order, kind, neg_flag=neg_flag)
    }
    if description is not None:
        options["description"] = description
    return options


def declarative_cli_flags(model: type) -> frozenset[str]:
    """Collect the fixed flag spellings emitted by a declarative CLI builder."""
    return frozenset(
        flag
        for field in model.model_fields.values()
        for flag in (
            (field.json_schema_extra or {}).get("cli_flag"),
            (field.json_schema_extra or {}).get("cli_neg_flag"),
        )
        if isinstance(flag, str)
    )


print_readable = partial(as_readable, md=True, display_str=True)


# A system prompt, a `-c` override or any other long value reaches a CLI as a single
# command-line argument. macOS refuses an argument list, environment included, past ARG_MAX
# (1,048,576 bytes from `getconf ARG_MAX`); Linux refuses one argument past MAX_ARG_STRLEN, 32
# pages (131,072 bytes with 4 KiB pages). So an argument of this many bytes does not start the
# CLI on macOS or on Linux with 4 KiB pages. A shorter one can still be refused there when the
# process starts, with the operating system's error. The bound is the same on every platform,
# so it also refuses an argument Linux with larger pages would take.
CLI_ARGUMENT_MAX_BYTES = 1_048_576


def refuse_oversized_argument(argument: bytes, what: str, cli: str) -> None:
    """Refuse ``argument`` when it is ``CLI_ARGUMENT_MAX_BYTES`` bytes or more. ``what`` names
    it in the refusal and ``cli`` names the program it was meant for, e.g. ``"Codex CLI"``."""
    size = len(argument)
    if size >= CLI_ARGUMENT_MAX_BYTES:
        raise ValueError(
            f"{what} reaches the {cli} as one command-line argument of {size:,} bytes, "
            f"and an argument of {CLI_ARGUMENT_MAX_BYTES:,} bytes or more does not start the "
            "CLI on macOS or on Linux with 4 KiB pages."
        )


def refuse_text_strict_utf8_cannot_encode(what: str, cli: str) -> ValueError:
    """The refusal for text holding a character strict UTF-8 cannot encode — a lone
    surrogate, which a child process cannot decode. Returned rather than raised so the
    caller names the input at the point it encodes it."""
    return ValueError(
        f"{what} holds a character strict UTF-8 cannot encode: a lone surrogate cannot "
        f"be passed to the {cli}."
    )


def nul_refusal_message(what: str) -> str:
    return f"{what} holds a NUL character, which no command-line argument can hold."


def refuse_oversized_command(
    cmd: list[str], cli: str, *, known_flags: frozenset[str] = frozenset()
) -> None:
    """Refuse arguments holding a NUL or at least ``CLI_ARGUMENT_MAX_BYTES`` bytes.

    ``cli`` names the program. Only a preceding token in ``known_flags`` is
    named as a flag; otherwise the argument is named by position. A known
    ``-c`` override is named by position even when its key looks printable.
    """
    for position, argument in enumerate(cmd[1:], start=1):
        previous = cmd[position - 1] if position > 1 else ""
        flag = str.__str__(previous) if isinstance(previous, str) else ""
        if flag == "-c" and flag in known_flags:
            # Named by position: an override's key can hold a secret as its value can.
            what = f"The -c override at argument {position}"
        elif flag in known_flags:
            what = f"The value of {flag}"
        else:
            what = f"Command-line argument {position}"
        # Measured in the bytes exec passes: os.fsencode is how an argument is encoded for
        # exec, so a path holding a byte that is not UTF-8 counts that byte once. The
        # argument is read with `str.__str__` first, so a caller's own `encode` is never
        # called here; a character the text cannot encode is refused after the handler,
        # naming the argument by its position or its flag, since the codec's error holds
        # the whole argument.
        if not issubclass(type(argument), str):
            raise TypeError(f"{what} must be text, not {type(argument).__name__}")
        try:
            encoded = os.fsencode(str.__str__(argument))
        except UnicodeEncodeError:
            encoded = None
        if encoded is None:
            raise refuse_text_strict_utf8_cannot_encode(what, cli)
        if b"\x00" in encoded:
            raise ValueError(nul_refusal_message(what))
        refuse_oversized_argument(encoded, what, cli)
