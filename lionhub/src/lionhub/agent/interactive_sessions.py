# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Named interactive sessions: a provider CLI run in a terminal and recorded by name.

``li session start <name> -a <profile>`` runs the profile's Claude Code or Codex CLI as an
interactive program in the terminal it was typed in, in the foreground, on the account the
profile or ``--account`` names. The session is one row of the state store's
``interactive_sessions`` table: at most one live row holds a name, and at most one holds a
terminal. ``resume`` relaunches an ended session's conversation, on the same account or
another; ``end`` stops a live one. See ADR-0143.

A session is live while its recorded process runs, that process named by its pid and start
time. Liveness is judged on every read: a row whose process has gone, and whose launching
``li`` process has gone too, is closed as found dead at the time of the read that found it.

The launcher also writes the program's pid to a file in the session's own directory under
``LIONAGI_HOME/sessions``, before the store write that records it, since a store write can
wait on a lock and a file write does not. A read that finds the launcher gone and no pid
recorded takes the pid from that file when it is provably the program's (see ``_adoptable``),
so a launcher killed in between does not leave a running program that ``end`` cannot reach.
A launcher killed between the program's start and that file's rename still leaves one.

The account's credential reaches the child's environment only. The row holds the account's
name, never its token. An account with ``max_concurrent`` has its slot (ADR-0133) held for
the session's life: taken before anything is recorded, and freed when the session ends or its
process is gone.
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import stat
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

__all__ = (
    "END_GRACE_SECONDS",
    "SESSION_PROVIDERS",
    "InteractiveSessionError",
    "SessionLaunch",
    "end_session",
    "get_session",
    "list_sessions",
    "plan_launch",
    "resume_session",
    "start_session",
    "validate_session_name",
)

_log = logging.getLogger(__name__)

#: The providers a session can run: the two whose CLI has an interactive mode lionagi drives.
SESSION_PROVIDERS = ("claude_code", "codex")
#: How long ``end`` waits for a signalled session to exit before it kills it.
END_GRACE_SECONDS = 5.0

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_EFFORT_RE = re.compile(r"[a-z]{1,16}")
_TABLE = "interactive_sessions"
# How often the launching process looks at its child, and at the Codex home for the thread.
_POLL_SECONDS = 0.5
_CODEX_LOOK_SECONDS = 2.0
# The file a launcher writes the program's pid to, in the session's own directory.
_LAUNCH_FILE = "launch.json"
# How a row's ``login`` names the machine's own logins (see ``SessionLaunch.login``).
_STORED_LOGIN = "stored"
_ENV_LOGIN = "env:"
_ROW_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


class InteractiveSessionError(RuntimeError):
    """A session operation refused, with the machine-result kind of the refusal."""

    def __init__(self, kind: str, message: str) -> None:
        self.kind = kind
        super().__init__(message)


def validate_session_name(name: object) -> str:
    """Return *name* when it can name a session: lowercase letters, digits, ``_`` and ``-``,
    starting with a letter or digit, at most 64 characters."""
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        shown = repr(name) if isinstance(name, str) and len(name) <= 64 else "that value"
        raise InteractiveSessionError(
            "invalid_input",
            f"{shown} is not a session name (lowercase letters, digits, '_' and '-', "
            "starting with a letter or digit, at most 64 characters).",
        )
    return name


# ── the launch ──────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SessionLaunch:
    """What one launch runs: the program, its environment and the account it counts against."""

    provider: str
    model: str | None
    effort: str | None
    binary: str
    env: dict[str, str] = field(repr=False)
    """The child's whole environment. Holds a Claude Code token, so it is kept out of repr."""
    account: str | None
    account_pool: str | None
    """``<provider>.<name>`` when the account has a ``max_concurrent``, else None."""
    account_cap: int
    codex_home: str | None
    """The Codex home the child runs under (a real path); None for Claude Code."""
    login: str | None = None
    """How the child signs in, in names only: ``account``, ``home`` (a Codex home chosen as the
    login), ``stored`` (the login kept in the machine's own home) or ``env:NAME[,NAME]``. None
    when that is not known."""
    options: tuple[str, ...] = ()
    """Arguments every launch carries, a resume's too."""

    def argv(self, conversation: str, *, resume: bool) -> list[str]:
        """The command line: a new conversation with this id, or the recorded one resumed.

        Claude Code takes the id lionagi mints (``--session-id``) and resumes it with
        ``--resume``; Codex names its own thread, so a new Codex session takes no id and a
        resume is ``codex resume <thread>``, which keeps the thread's own model.
        """
        if self.provider == "claude_code":
            argv = [self.binary, "--resume" if resume else "--session-id", conversation]
            if self.model:
                argv += ["--model", self.model]
            if self.effort:
                argv += ["--effort", self.effort]
            return argv
        if resume:
            return [self.binary, "resume", *self.options, conversation]
        argv = [self.binary, *self.options]
        if self.model:
            argv += ["-m", self.model]
        if self.effort:
            argv += ["-c", f'model_reasoning_effort="{self.effort}"']
        return argv


def _profile_model(profile_name: str, cwd: Path) -> tuple[str, str, str | None, Any]:
    """``(provider, model, effort, profile)`` for an agent profile, refused unless its model
    names Claude Code or Codex."""
    from lionagi._errors import ConfigurationError
    from lionhub.agent.subscription_accounts import account_provider
    from lionhub.orchestration.spawn import load_agent_profile
    from lionhub.providers.model_spec import parse_model_spec

    try:
        profile = load_agent_profile(profile_name, cwd=cwd)
    except FileNotFoundError as exc:
        raise InteractiveSessionError("not_found", str(exc)) from None
    except (ConfigurationError, ValueError) as exc:
        raise InteractiveSessionError("invalid_input", str(exc)) from None
    if not isinstance(profile.model, str) or not profile.model.strip():
        raise InteractiveSessionError(
            "invalid_input", f"agent profile {profile_name!r} names no model."
        )
    try:
        spec = parse_model_spec(profile.model.strip())
    except ValueError as exc:
        raise InteractiveSessionError("invalid_input", str(exc)) from None
    raw_provider, _, model = spec.model.partition("/")
    provider = account_provider(raw_provider) if model else None
    if provider not in SESSION_PROVIDERS:
        raise InteractiveSessionError(
            "invalid_input",
            f"agent profile {profile_name!r} runs {profile.model!r}; an interactive session "
            "runs a Claude Code or Codex model, named with its provider (for example "
            "claude/opus or codex/gpt-6).",
        )
    effort = profile.effort or spec.effort
    if effort is not None and not _EFFORT_RE.fullmatch(str(effort)):
        raise InteractiveSessionError(
            "invalid_input", f"agent profile {profile_name!r}: {effort!r} is not an effort level."
        )
    return provider, model, effort, profile


def _codex_env_logins(env: Mapping[str, str]) -> tuple[str, ...] | None:
    """The variables a Codex session with *env* could sign in with: none when it uses the login
    its home stores. None when its configuration cannot be read, which is Codex's own refusal
    to make."""
    from lionagi._errors import ConfigurationError
    from lionhub.providers.openai.codex import _codex_session_login

    try:
        login = _codex_session_login(env, account=False)
    except ConfigurationError:
        return None
    names = login.selected.union(*(stop.names for stop in login.stops))
    return tuple(sorted(name for name in names if env.get(name, "").strip()))


def _recorded_env_logins(login: str) -> tuple[str, ...] | None:
    """The variables a recorded *login* names; None for a login chosen by an account or a home."""
    if login == _STORED_LOGIN:
        return ()
    if login.startswith(_ENV_LOGIN):
        return tuple(login.removeprefix(_ENV_LOGIN).split(","))
    return None


def _login_words(names: tuple[str, ...]) -> str:
    return ", ".join(names) if names else "the login stored in its Codex home"


def _same_login_env(env: dict[str, str], names: tuple[str, ...]) -> dict[str, str]:
    """*env* without the Codex logins the session did not start with; refused when one it did
    start with is not set."""
    from lionhub.providers._child_environment import _CODEX_LOGIN_ORDER

    missing = [name for name in names if not env.get(name, "").strip()]
    if missing:
        raise InteractiveSessionError(
            "conflict",
            f"the session signed in with {', '.join(missing)}, which is not set here; set it, "
            "or resume on an account with --account.",
        )
    return {k: v for k, v in env.items() if k in names or k not in _CODEX_LOGIN_ORDER}


def plan_launch(
    provider: str,
    *,
    model: str | None,
    effort: str | None,
    account: str | None,
    codex_home: str | None = None,
    login: str | None = None,
    parent_env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> SessionLaunch:
    """Resolve the program, the account and the child environment for one launch.

    The account is resolved as a leg's is (``resolve_leg_account``): a name that does not
    resolve refuses, with no fallback to the machine's own login. The two names a capped
    account sets for admission are taken out of the child's environment, and so is everything
    a non-interactive child agent is not handed (``_apply_child_env``, ``_withhold_from_child``).

    *codex_home* alone is a home chosen as the login. With the *login* a Codex session recorded
    (``stored`` or ``env:...``) it is only where the thread is: the session signs in as it did,
    or is refused.
    """
    from lionagi._errors import ConfigurationError
    from lionagi.service.accounts._secret_resolution import resolve_secret_lookup_config
    from lionagi.settings import SettingsLocationError
    from lionhub.agent._child_env_settings import ALLOW_LIST, resolve_child_env
    from lionhub.agent.subscription_accounts import (
        SubscriptionAccountError,
        resolve_leg_account,
        validate_codex_home,
    )
    from lionhub.providers._child_environment import (
        chosen_names,
        take_inherited_names,
        with_child_values,
    )
    from lionhub.providers._cli_subprocess import (
        _apply_child_env,
        _withhold_from_child,
        claude_code_auth_env,
        discover_cli,
    )
    from lionhub.providers._subagent_admission import (
        SubagentAdmissionRefusedError,
        account_admission,
        without_account_names,
    )
    from lionhub.providers.anthropic._child_env import ClaudeLaunch
    from lionhub.providers.openai.codex import (
        _codex_home_auth_env,
        _codex_session_login,
        _without_login_in_commands,
    )

    work = Path.cwd() if cwd is None else cwd
    options: list[str] = []
    source = with_child_values(parent_env)
    recorded = None
    if codex_home is not None and login is not None:
        recorded = _recorded_env_logins(login)
    try:
        if recorded is not None:
            home = validate_codex_home(codex_home)
            source = with_child_values(_same_login_env(source, recorded), {"CODEX_HOME": home})
            codex_home = None
        leg = resolve_leg_account(
            provider, account=account, codex_home=codex_home, parent_env=source
        )
    except SubscriptionAccountError as exc:
        raise InteractiveSessionError("invalid_input", str(exc)) from None
    env = dict(leg.env) if leg is not None else without_account_names(source)
    try:
        pool, cap = account_admission(env)
    except SubagentAdmissionRefusedError as exc:
        raise InteractiveSessionError("invalid_input", str(exc)) from None
    env = without_account_names(env)
    if provider == "claude_code":
        select_login = ClaudeLaunch(
            work, chosen_names(env), account=leg is not None, interactive=True
        ).login
    else:
        select_login = partial(_codex_session_login, account=leg is not None)
    inherited = take_inherited_names(env)
    try:
        lookup = resolve_secret_lookup_config().lookup
        declared = () if lookup is None else lookup.names
        listed, auth_env = _apply_child_env(
            env,
            inherited,
            select_login,
            claude_code_auth_env if provider == "claude_code" else _codex_home_auth_env,
            declared,
        )
        if provider == "codex" and inherited is not None and resolve_child_env().mode == ALLOW_LIST:
            logins = select_login(listed).selected
            options = _without_login_in_commands(logins, [], work, listed)
    except (ConfigurationError, SettingsLocationError) as exc:
        raise InteractiveSessionError("invalid_input", str(exc)) from None
    env = dict(listed)
    # The lookup's names are withheld and never filled here: a session signs in as the terminal
    # it was started from does, or on its account.
    _withhold_from_child(env, auth_env, declared)
    signs_in = "account" if account is not None else None if leg is None else "home"
    home = None
    if provider == "codex":
        home = os.path.realpath(env.get("CODEX_HOME") or str(Path.home() / ".codex"))
        names = _codex_env_logins(env) if leg is None else None
        if names is not None:
            if recorded is not None and set(names) != set(recorded):
                raise InteractiveSessionError(
                    "conflict",
                    f"the session signed in with {_login_words(recorded)}, and its Codex "
                    f"configuration now selects {_login_words(names)}.",
                )
            signs_in = _ENV_LOGIN + ",".join(names) if names else _STORED_LOGIN
        elif recorded is not None:
            signs_in = login
    found, binary = discover_cli("claude" if provider == "claude_code" else "codex")
    if not found or binary is None:
        program = "claude" if provider == "claude_code" else "codex"
        raise InteractiveSessionError(
            "unavailable", f"the {program} CLI was not found on PATH or in its usual places."
        )
    return SessionLaunch(
        provider=provider,
        model=model,
        effort=effort,
        binary=binary,
        env=env,
        account=None if leg is None else leg.record.get("account"),
        account_pool=pool,
        account_cap=cap,
        codex_home=home,
        login=signs_in,
        options=tuple(options),
    )


async def _take_slot(launch: SessionLaunch) -> Any:
    """The account's slot, or an empty lease for an account with no cap. Refused at once
    when the account is at its cap: a session is started by a person at a terminal, who is
    told rather than kept waiting."""
    from lionhub.providers._subagent_admission import (
        ADMIT_WAIT_ENV,
        SubagentAdmissionRefusedError,
        SubagentLease,
        admit_subagent,
    )

    if launch.account_pool is None:
        return SubagentLease()
    try:
        # Only the account's pool: the machine-wide caps bound background agents, and a
        # session is a person's terminal, so the environment that would name them is empty.
        return await admit_subagent(
            engine=None,
            workload="light",
            environ={ADMIT_WAIT_ENV: "0"},
            account=launch.account_pool,
            account_cap=launch.account_cap,
        )
    except SubagentAdmissionRefusedError as exc:
        raise InteractiveSessionError("conflict", str(exc)) from None


# ── liveness ────────────────────────────────────────────────────────────────────────────────


def _is_pid(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _process_alive(pid: object, started: object) -> bool | None:
    """True when *pid* is still the process that started at *started*; False when it is gone
    or names another process; None when that cannot be told: the process table could not be
    read, or a pid that exists has no start time recorded to compare with."""
    from lionagi.ln._proc import process_create_time, start_time_matches

    if not _is_pid(pid):
        return False
    state, observed = process_create_time(pid)  # type: ignore[arg-type]
    if state == "unknown":
        return None
    if state == "gone" or observed is None:
        return False
    if not isinstance(started, (int, float)) or isinstance(started, bool):
        # The start time could not be read when the row was written: the pid exists, and
        # whether it is still that process cannot be checked (D4).
        return None
    return start_time_matches(observed, float(started))


# ── the launch file ─────────────────────────────────────────────────────────────────────────


def _launch_dir(row_id: object) -> Path | None:
    """``LIONAGI_HOME/sessions/<row id>``; None for an id that cannot name a directory."""
    from lionagi._paths import checked_lionagi_home

    if not isinstance(row_id, str) or not _ROW_ID_RE.fullmatch(row_id):
        return None
    return checked_lionagi_home("interactive session launch files") / "sessions" / row_id


def _private_dir(directory: Path) -> bool:
    """Whether *directory* is a directory, not a link, owned by this user and closed to others."""
    info = os.lstat(directory)
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def _make_launch_dir(row_id: str) -> Path | None:
    """The session's own directory (0700), made before its program starts; None when it
    cannot be made, and the launch then goes on without the file."""
    from lionagi._errors import ConfigurationError

    try:
        directory = _launch_dir(row_id)
        if directory is None:
            return None
        directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.mkdir(mode=0o700, exist_ok=True)
        return directory if _private_dir(directory) else None
    except (OSError, ConfigurationError):
        return None


def _write_launch_file(
    directory: Path, *, launch: int, group: int, pid: int, started: float | None
) -> None:
    """Write the launcher's process group and the program's pid and start time, in one write
    to a temporary name renamed into place, so a reader sees all of it or none of it."""
    body = json.dumps({"launch": launch, "group": group, "pid": pid, "pid_started": started})
    temp = directory / f".{_LAUNCH_FILE}.{os.getpid()}"
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, body.encode())
        finally:
            os.close(fd)
        os.replace(temp, directory / _LAUNCH_FILE)
    except OSError:
        try:
            os.unlink(temp)
        except OSError:
            pass


def _drop_launch_dir(row_id: object) -> None:
    """Remove the session's directory and the files in it; a directory not there is fine."""
    from lionagi._errors import ConfigurationError

    try:
        directory = _launch_dir(row_id)
        if directory is None or not _private_dir(directory):
            return
        for entry in os.listdir(directory):
            os.unlink(directory / entry)
        os.rmdir(directory)
    except (OSError, ConfigurationError):
        pass


def _read_launch_file(row_id: object) -> dict[str, Any] | None:
    from lionagi._errors import ConfigurationError

    try:
        directory = _launch_dir(row_id)
        if directory is None or not _private_dir(directory):
            return None
        fd = os.open(directory / _LAUNCH_FILE, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            data = os.read(fd, 4096)
        finally:
            os.close(fd)
        record = json.loads(data)
    except (OSError, ValueError, ConfigurationError):
        return None
    return record if isinstance(record, dict) else None


def _adoptable(row: Mapping[str, Any]) -> tuple[int, float] | None:
    """The program's pid and start time from the session's launch file, when that pid is
    provably the program this launch started; else None.

    It is, when the file was written for this launch, the pid is alive with the start time
    the launcher read (where it read one), that start is not before the launcher's own,
    and the pid is in the process group the launcher ran in, which its program shares.

    The two start times come from the process table and are compared with each other,
    never with the row's ``started_at``: that is the wall clock, and on Linux a process's
    start time is derived from a boot time kept in whole seconds, so it can read up to a
    second earlier than the wall clock did at the same moment. A row without the
    launcher's start time adopts nothing.
    """
    from lionagi.ln._proc import CREATE_TIME_TOLERANCE, process_create_time, start_time_matches

    record = _read_launch_file(row.get("id"))
    if record is None or record.get("launch") != row.get("launch"):
        return None
    pid, group, recorded = record.get("pid"), record.get("group"), record.get("pid_started")
    if not (_is_pid(pid) and _is_pid(group)):
        return None
    state, observed = process_create_time(pid)
    if state != "found" or observed is None:
        return None
    launcher_started = row.get("holder_started")
    if (
        not isinstance(launcher_started, (int, float))
        or isinstance(launcher_started, bool)
        or observed < float(launcher_started) - CREATE_TIME_TOLERANCE
    ):
        return None
    if isinstance(recorded, (int, float)) and not isinstance(recorded, bool):
        if not start_time_matches(observed, float(recorded)):
            return None
    elif recorded is not None:
        return None
    try:
        if os.getpgid(pid) != group:
            return None
    except OSError:
        return None
    return pid, observed


def _state(row: Mapping[str, Any]) -> str:
    """``ended``, ``live``, ``starting`` (launched, child not yet recorded), ``ending`` (the
    child has gone and its launching process is recording it) or ``dead`` (both have gone
    with no end recorded). A process table that cannot be read counts as running."""
    if row.get("ended_at") is not None:
        return "ended"
    child = _process_alive(row.get("pid"), row.get("pid_started"))
    if child is not False:
        return "live"
    holder = _process_alive(row.get("holder_pid"), row.get("holder_started"))
    if holder is False:
        return "dead"
    return "starting" if row.get("pid") is None else "ending"


async def _judge(db: Any, row: dict[str, Any], *, persist: bool) -> dict[str, Any]:
    """*row* with its ``state``; a dead row is closed as found dead at this read's time.

    With *persist* False (a read-only store) the row is reported as it would be closed and
    ``recorded`` says the store was not written.
    """
    state = _state(row)
    row = dict(row)
    if state == "dead" and row.get("pid") is None:
        # The launcher is gone before it recorded its program: the program may still run,
        # named in the launch file the launcher wrote first.
        adopted = _adoptable(row)
        if adopted is not None:
            pid, started = adopted
            if not persist:
                row.update(pid=pid, pid_started=started)
                row.update(state=_state(row), recorded=False)
                return row
            await db.execute(
                f"UPDATE {_TABLE} SET pid = :pid, pid_started = :started, "  # noqa: S608
                "updated_at = :now WHERE id = :id AND launch = :launch AND pid IS NULL "
                "AND ended_at IS NULL",
                {
                    "pid": pid,
                    "started": started,
                    "now": time.time(),
                    "id": row["id"],
                    "launch": row["launch"],
                },
            )
            _drop_launch_dir(row["id"])
            fresh = await _row_by_id(db, row["id"])
            if fresh is not None:
                return await _judge(db, fresh, persist=persist)
    if state != "dead":
        row["state"] = state
        return row
    now = time.time()
    if persist:
        await db.execute(
            f"UPDATE {_TABLE} SET ended_at = :now, "  # noqa: S608, a fixed table name
            "end_reason = COALESCE(end_reason, 'found_dead'), updated_at = :now "
            "WHERE id = :id AND launch = :launch AND ended_at IS NULL",
            {"now": now, "id": row["id"], "launch": row["launch"]},
        )
        _drop_launch_dir(row["id"])
        fresh = await _row_by_id(db, row["id"])
        if fresh is not None:
            fresh["state"] = "ended" if fresh.get("ended_at") is not None else _state(fresh)
            return fresh
    row.update(ended_at=now, end_reason=row.get("end_reason") or "found_dead", state="ended")
    row["recorded"] = False
    return row


# ── the store ───────────────────────────────────────────────────────────────────────────────


def _decode(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    accounts = row.get("accounts")
    if isinstance(accounts, (str, bytes)):
        try:
            row["accounts"] = json.loads(accounts)
        except ValueError:
            row["accounts"] = []
    elif accounts is None:
        row["accounts"] = []
    return row


async def _row_by_id(db: Any, row_id: str) -> dict[str, Any] | None:
    return _decode(
        await db.fetch_one(f"SELECT * FROM {_TABLE} WHERE id = :id", {"id": row_id})  # noqa: S608
    )


async def _newest(db: Any, name: str) -> dict[str, Any] | None:
    return _decode(
        await db.fetch_one(
            f"SELECT * FROM {_TABLE} WHERE name = :name "  # noqa: S608
            "ORDER BY ended_at IS NOT NULL, started_at DESC, id DESC LIMIT 1",
            {"name": name},
        )
    )


async def _clear_dead(db: Any, *, name: str, terminal: str | None) -> list[dict[str, Any]]:
    """Close the dead rows that hold *name* or *terminal*; the live ones that still do."""
    rows = await db.fetch_all(
        f"SELECT * FROM {_TABLE} WHERE ended_at IS NULL "  # noqa: S608
        "AND (name = :name OR terminal = :terminal)",
        {"name": name, "terminal": terminal},
    )
    held = []
    for row in rows:
        judged = await _judge(db, _decode(row) or row, persist=True)
        if judged["state"] != "ended":
            held.append(judged)
    return held


def _refuse_held(name: str, terminal: str | None, held: list[dict[str, Any]]) -> None:
    for row in held:
        where = f"pid {row.get('pid')}" if row.get("pid") else "starting"
        if row["name"] == name:
            raise InteractiveSessionError(
                "conflict",
                f"session {name!r} is {row['state']} ({where} on {row.get('terminal')}); "
                f"end it with `li session end {name}` first.",
            )
        raise InteractiveSessionError(
            "conflict",
            f"this terminal ({terminal}) already runs session {row['name']!r} ({where}); "
            "a terminal holds one session.",
        )


async def _write(db: Any, sql: str, params: dict[str, Any]) -> int:
    """Run one write and return how many rows it changed."""
    from sqlalchemy import text

    async with db.transaction() as conn:
        result = await conn.execute(text(sql), params)
        return int(result.rowcount or 0)


def _integrity_error() -> type[BaseException]:
    from sqlalchemy.exc import IntegrityError

    return IntegrityError


# ── reads ───────────────────────────────────────────────────────────────────────────────────


async def _present(db: Any) -> bool:
    """Whether the store has the sessions table.

    A writable open creates it. A store at the current schema version that has only been
    opened read-only, or in compatibility mode, since the table was added may not have it,
    and holds no session then.
    """
    if db.dialect == "sqlite":
        sql = "SELECT name FROM sqlite_master WHERE type = 'table' AND name = :table"
    else:
        sql = (
            "SELECT table_name AS name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name = :table"
        )
    return await db.fetch_one(sql, {"table": _TABLE}) is not None


async def _records_login(db: Any) -> bool:
    """Whether the table has the ``login`` column, which a writable open adds; a store written in
    compatibility mode may lack it, and its sessions then record no login."""
    if db.dialect == "sqlite":
        sql = "SELECT name FROM pragma_table_info(:table) WHERE name = 'login'"
    else:
        sql = (
            "SELECT column_name AS name FROM information_schema.columns WHERE "
            "table_schema = current_schema() AND table_name = :table AND column_name = 'login'"
        )
    return await db.fetch_one(sql, {"table": _TABLE}) is not None


async def _record_login(db: Any, row_id: str, launch_no: int, login: str | None) -> None:
    if await _records_login(db):
        await _write(
            db,
            f"UPDATE {_TABLE} SET login = :login WHERE id = :id AND launch = :launch",  # noqa: S608
            {"login": login, "id": row_id, "launch": launch_no},
        )


async def list_sessions(
    db: Any, *, include_ended: bool = False, limit: int = 50, persist: bool = True
) -> list[dict[str, Any]]:
    """Sessions newest first, each with its ``state`` judged now: the live ones, or with
    *include_ended* every session up to *limit*.

    With *persist* False (a store opened read-only) a session found dead is reported as
    ended without the store being written; the next writable read records it.
    """
    if not await _present(db):
        return []
    where = "" if include_ended else " WHERE ended_at IS NULL"
    rows = await db.fetch_all(
        f"SELECT * FROM {_TABLE}{where} ORDER BY started_at DESC, id DESC LIMIT :limit",  # noqa: S608
        {"limit": limit},
    )
    judged = [await _judge(db, _decode(row) or row, persist=persist) for row in rows]
    if include_ended:
        return judged
    return [row for row in judged if row["state"] != "ended"]


async def get_session(db: Any, name: str, *, persist: bool = True) -> dict[str, Any]:
    """The session named *name* (its live row, else its newest), with ``state`` judged now."""
    validate_session_name(name)
    row = await _newest(db, name) if await _present(db) else None
    if row is None:
        raise InteractiveSessionError("not_found", f"no session named {name!r}.")
    return await _judge(db, row, persist=persist)


# ── start and resume ────────────────────────────────────────────────────────────────────────


def _holder_identity() -> tuple[int, float | None]:
    from lionagi.ln._proc import process_create_time

    state, started = process_create_time(os.getpid())
    return os.getpid(), started if state == "found" else None


def _rollout_start(meta: Mapping[str, Any], info: os.stat_result) -> float | None:
    """When a rollout's conversation started: its ``session_meta`` timestamp, else the file's
    creation time where the platform records one; None when neither is known."""
    stamp = meta.get("timestamp")
    if isinstance(stamp, str) and stamp:
        try:
            parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.timestamp()
    born = getattr(info, "st_birthtime", None)
    return float(born) if isinstance(born, (int, float)) and born > 0 else None


def _codex_thread(home: str, cwd: str, since: float, taken: set[str]) -> str | None:
    """The thread a Codex child started in *cwd* after *since*, read from the rollout it
    wrote under *home*; None while there is none, or more than one candidate.

    A rollout is a candidate by its own start (D2), never by when it was last written: an older
    conversation still being written in the same directory is not the one this launch began.
    A rollout whose start cannot be read is never a candidate.
    """
    from lionhub.state.codex_mirror import session_meta

    sessions = Path(home) / "sessions"
    found: set[str] = set()
    real_cwd = os.path.realpath(cwd)
    try:
        paths = list(sessions.glob("*/*/*/rollout-*.jsonl"))
    except OSError:
        return None
    for path in paths:
        try:
            info = path.stat()
            # A file not written since the launch cannot hold a conversation it began.
            if info.st_mtime < since - 1:
                continue
            with path.open(encoding="utf-8") as handle:
                first = handle.readline(1 << 20)
            meta = session_meta(json.loads(first))
        except (OSError, ValueError):
            continue
        if not meta or not meta.get("cwd"):
            continue
        started = _rollout_start(meta, info)
        if started is None or started < since - 1:
            continue
        if os.path.realpath(meta["cwd"]) != real_cwd:
            continue
        thread = meta.get("thread_uid") or meta.get("rollout_uid")
        if thread and thread not in taken:
            found.add(thread)
    return found.pop() if len(found) == 1 else None


async def _codex_threads_taken(db: Any) -> set[str]:
    rows = await db.fetch_all(
        f"SELECT provider_session_id FROM {_TABLE} "  # noqa: S608
        "WHERE provider = 'codex' AND provider_session_id IS NOT NULL"
    )
    return {row["provider_session_id"] for row in rows}


async def _run_launch(
    store: Callable[[], Any],
    *,
    row_id: str,
    launch_no: int,
    launch: SessionLaunch,
    argv: list[str],
    cwd: str,
    lease: Any,
    conversation: str | None,
    popen: Callable[..., Any],
) -> int:
    """Run the child in this terminal until it exits, keeping its row and slot current; its
    exit status, which is 128 + N when signal N ended it, as a shell reports a job."""
    from lionagi.ln._proc import process_create_time
    from lionagi.ln.concurrency import sleep

    started_at = time.time()
    launch_dir = _make_launch_dir(row_id)
    try:
        child = popen(argv, cwd=cwd, env=launch.env)
    except OSError as exc:
        _drop_launch_dir(row_id)
        try:
            async with store() as db:
                await db.execute(
                    f"UPDATE {_TABLE} SET ended_at = :now, end_reason = 'failed_to_start', "  # noqa: S608
                    "updated_at = :now WHERE id = :id AND launch = :launch AND ended_at IS NULL",
                    {"now": time.time(), "id": row_id, "launch": launch_no},
                )
        finally:
            # Nothing runs under the slot, so it is given back whether or not the row closes.
            lease.release()
        raise InteractiveSessionError(
            "unavailable", f"{argv[0]} could not be started ({type(exc).__name__})."
        ) from None
    # The terminal's interrupt and quit keys reach the child, which shares this process
    # group; this process waits for the child through them, as a shell waits for its job.
    previous = {}
    for signum in (signal.SIGINT, signal.SIGQUIT):
        try:
            previous[signum] = signal.signal(signum, signal.SIG_IGN)
        except ValueError:  # not the main thread: the caller's handlers stay
            pass
    try:
        state, child_started = process_create_time(child.pid)
        child_started = child_started if state == "found" else None
        if launch_dir is not None:
            # Before the store write, which can wait on a lock: a launcher killed meanwhile
            # leaves its program findable through this file.
            _write_launch_file(
                launch_dir,
                launch=launch_no,
                group=os.getpgrp(),
                pid=child.pid,
                started=child_started,
            )
        lease.record_child(child.pid, child_started)
        async with store() as db:
            await db.execute(
                f"UPDATE {_TABLE} SET pid = :pid, pid_started = :started, "  # noqa: S608
                "updated_at = :now WHERE id = :id AND launch = :launch",
                {
                    "pid": child.pid,
                    "started": child_started,
                    "now": time.time(),
                    "id": row_id,
                    "launch": launch_no,
                },
            )
        looked = 0.0
        while child.poll() is None:
            await sleep(_POLL_SECONDS)
            if conversation is None and launch.codex_home is not None:
                looked += _POLL_SECONDS
                if looked >= _CODEX_LOOK_SECONDS:
                    looked = 0.0
                    conversation = await _record_codex_thread(
                        store, row_id, launch.codex_home, cwd, started_at
                    )
        if conversation is None and launch.codex_home is not None:
            await _record_codex_thread(store, row_id, launch.codex_home, cwd, started_at)
        code = child.returncode
        async with store() as db:
            await db.execute(
                f"UPDATE {_TABLE} SET ended_at = COALESCE(ended_at, :now), "  # noqa: S608
                "exit_code = COALESCE(exit_code, :code), "
                "end_reason = COALESCE(end_reason, 'exited'), updated_at = :now "
                "WHERE id = :id AND launch = :launch",
                {"now": time.time(), "code": code, "id": row_id, "launch": launch_no},
            )
        _drop_launch_dir(row_id)
        # The row keeps the child's own return code, -N for signal N, which no exit code can
        # be; the caller exits with the shell's 128 + N, which a status of -N would wrap to.
        return 128 - code if code < 0 else code
    finally:
        # The slot is held while the child lives (D3). After a failed write or a cancellation
        # with the child still running it is left to ADR-0133's cleanup, which the child
        # recorded on the lease keeps from freeing it while that child runs.
        if child.poll() is not None:
            lease.release()
        for signum, handler in previous.items():
            signal.signal(signum, handler)


# Writes a Codex thread onto one row only while no other row holds it, so two sessions that
# found the same rollout leave it on one of them. Where two claims can both pass the NOT
# EXISTS before either commits (PostgreSQL), the store's unique index on Codex threads
# refuses the later one.
_CLAIM_CODEX_THREAD = (
    f"UPDATE {_TABLE} SET provider_session_id = :thread, updated_at = :now "  # noqa: S608
    "WHERE id = :id AND provider_session_id IS NULL AND NOT EXISTS ("
    f"SELECT 1 FROM {_TABLE} AS other WHERE other.provider = 'codex' "
    "AND other.provider_session_id = :thread)"
)


async def _record_codex_thread(
    store: Callable[[], Any], row_id: str, home: str, cwd: str, since: float
) -> str | None:
    async with store() as db:
        thread = _codex_thread(home, cwd, since, await _codex_threads_taken(db))
        if thread is None:
            return None
        try:
            changed = await _write(
                db, _CLAIM_CODEX_THREAD, {"thread": thread, "now": time.time(), "id": row_id}
            )
        except _integrity_error():
            # The unique index refused it: another row took the thread first.
            changed = 0
    return thread if changed == 1 else None


def _store_factory(store: Callable[[], Any] | None) -> Callable[[], Any]:
    if store is not None:
        return store
    from lionhub.state.db import StateDB

    return StateDB


async def start_session(
    name: str,
    *,
    profile: str,
    terminal: str,
    cwd: str | os.PathLike[str] | None = None,
    account: str | None = None,
    store: Callable[[], Any] | None = None,
    parent_env: Mapping[str, str] | None = None,
    popen: Callable[..., Any] = subprocess.Popen,
) -> int:
    """Start session *name* in *terminal* and run it until its program exits; its exit status
    (128 + N when signal N ended the program).

    Refused, with nothing recorded: the store has no sessions table; a live session already
    holds the name or the terminal; the profile does not run Claude Code or Codex; the account
    does not resolve; the account's slot is taken.
    """
    from lionagi.ln.concurrency import run_sync

    validate_session_name(name)
    store = _store_factory(store)
    work = Path(cwd if cwd is not None else os.getcwd()).resolve()
    if not work.is_dir():
        raise InteractiveSessionError("invalid_input", f"{str(work)!r} is not a directory.")
    provider, model, effort, loaded = _profile_model(profile, work)
    launch = await run_sync(
        plan_launch,
        provider,
        model=model,
        effort=effort,
        account=account if account is not None else loaded.account,
        codex_home=None if account is not None else loaded.codex_home,
        parent_env=parent_env,
        cwd=work,
    )
    async with store() as db:
        if not await _present(db):
            # Checked before the slot is taken: nothing could record the session.
            raise InteractiveSessionError(
                "unavailable",
                f"the state store has no {_TABLE} table (it was opened without applying the "
                "schema), so the session cannot be recorded; nothing was started.",
            )
        _refuse_held(name, terminal, await _clear_dead(db, name=name, terminal=terminal))
    lease = await _take_slot(launch)
    try:
        conversation = str(uuid.uuid4()) if provider == "claude_code" else None
        row_id = uuid.uuid4().hex
        holder_pid, holder_started = _holder_identity()
        now = time.time()
        async with store() as db:
            try:
                await db.execute(
                    f"INSERT INTO {_TABLE} (id, name, profile, provider, model, effort, "  # noqa: S608
                    "account, codex_home, provider_session_id, cwd, terminal, holder_pid, "
                    "holder_started, launch, started_at, accounts, updated_at) VALUES (:id, "
                    ":name, :profile, :provider, :model, :effort, :account, :codex_home, "
                    ":conversation, :cwd, :terminal, :holder_pid, :holder_started, 1, :now, "
                    "'[]', :now)",
                    {
                        "id": row_id,
                        "name": name,
                        "profile": profile,
                        "provider": provider,
                        "model": model,
                        "effort": effort,
                        "account": launch.account,
                        "codex_home": launch.codex_home,
                        "conversation": conversation,
                        "cwd": str(work),
                        "terminal": terminal,
                        "holder_pid": holder_pid,
                        "holder_started": holder_started,
                        "now": now,
                    },
                )
            except _integrity_error():
                _refuse_held(name, terminal, await _clear_dead(db, name=name, terminal=terminal))
                raise InteractiveSessionError(
                    "conflict", f"session {name!r} or this terminal was taken meanwhile."
                ) from None
            await _record_login(db, row_id, 1, launch.login)
        argv = launch.argv(conversation or "", resume=False)
    except BaseException:
        lease.release()
        raise
    return await _run_launch(
        store,
        row_id=row_id,
        launch_no=1,
        launch=launch,
        argv=argv,
        cwd=str(work),
        lease=lease,
        conversation=conversation,
        popen=popen,
    )


async def resume_session(
    name: str,
    *,
    terminal: str,
    account: str | None = None,
    store: Callable[[], Any] | None = None,
    parent_env: Mapping[str, str] | None = None,
    popen: Callable[..., Any] = subprocess.Popen,
) -> int:
    """Relaunch ended session *name*'s conversation in *terminal* on *account* (default: the
    one it last ran on) and run it until its program exits; its exit status (128 + N when
    signal N ended the program).

    Refused: the session is live; its first launch never recorded the program as started; no
    conversation id was recorded; a Codex session would move
    to another Codex home, where ``codex resume`` cannot find the thread; the account does not
    resolve or its slot is taken; another live session holds the terminal.
    """
    from lionagi.ln.concurrency import run_sync
    from lionhub.agent.subscription_accounts import _CODEX_OUTRANKING_ENV

    validate_session_name(name)
    store = _store_factory(store)
    async with store() as db:
        row = await get_session(db, name)
        _refuse_held(name, terminal, await _clear_dead(db, name=name, terminal=terminal))
    if row["state"] != "ended":
        raise InteractiveSessionError("conflict", f"session {name!r} is {row['state']}.")
    if int(row["launch"]) == 1 and (
        row.get("end_reason") == "failed_to_start" or row.get("pid") is None
    ):
        # A Claude Code row holds the conversation id chosen before the launch. A first launch
        # that failed to start the program, or whose launcher was gone before the program's
        # pid was recorded (then found dead), shows no conversation behind that id.
        raise InteractiveSessionError(
            "conflict",
            f"session {name!r} never recorded its program as started, so there is no "
            "conversation to resume; start it again with `li session start`.",
        )
    conversation = row.get("provider_session_id")
    if not conversation:
        raise InteractiveSessionError(
            "conflict",
            f"session {name!r} has no recorded conversation id (its Codex rollout was never "
            "found), so there is nothing to resume.",
        )
    cwd = row["cwd"]
    if not os.path.isdir(cwd):
        raise InteractiveSessionError(
            "conflict", f"session {name!r} ran in {cwd!r}, which is no longer a directory."
        )
    target = account if account is not None else row.get("account")
    launch = await run_sync(
        plan_launch,
        row["provider"],
        model=row.get("model"),
        effort=row.get("effort"),
        account=target,
        codex_home=row.get("codex_home") if target is None else None,
        login=row.get("login") if target is None else None,
        parent_env=parent_env,
        cwd=Path(cwd),
    )
    if row["provider"] == "codex" and launch.codex_home != row.get("codex_home"):
        raise InteractiveSessionError(
            "conflict",
            f"session {name!r} wrote its thread under Codex home {row.get('codex_home')!r}, "
            f"and account {target!r} runs under {launch.codex_home!r}; codex resume finds a "
            "thread only in the home that wrote it, so a Codex session resumes on an account "
            "with the same home.",
        )
    if row["provider"] == "codex" and target is None and row.get("login") is None:
        given = os.environ if parent_env is None else parent_env
        dropped = [name for name in _CODEX_OUTRANKING_ENV if given.get(name, "").strip()]
        if dropped:
            _log.warning(
                "session %r has no record of how it signed in, so it resumes on the login stored "
                "in its Codex home; not passed on: %s",
                name,
                ", ".join(dropped),
            )
    lease = await _take_slot(launch)
    try:
        holder_pid, holder_started = _holder_identity()
        now = time.time()
        moves = [
            *row.get("accounts", []),
            {"from": row.get("account"), "to": launch.account, "at": now},
        ]
        launch_no = int(row["launch"]) + 1
        async with store() as db:
            try:
                changed = await _write(
                    db,
                    f"UPDATE {_TABLE} SET launch = :next, terminal = :terminal, "  # noqa: S608
                    "holder_pid = :holder_pid, holder_started = :holder_started, pid = NULL, "
                    "pid_started = NULL, ended_at = NULL, end_reason = NULL, exit_code = NULL, "
                    "account = :account, accounts = :accounts, updated_at = :now "
                    "WHERE id = :id AND launch = :launch AND ended_at IS NOT NULL",
                    {
                        "next": launch_no,
                        "terminal": terminal,
                        "holder_pid": holder_pid,
                        "holder_started": holder_started,
                        "account": launch.account,
                        "accounts": json.dumps(moves),
                        "now": now,
                        "id": row["id"],
                        "launch": row["launch"],
                    },
                )
            except _integrity_error():
                changed = 0
            if changed == 1 and target is not None:
                # Without an account a resume keeps the row's login, or its absence.
                await _record_login(db, row["id"], launch_no, launch.login)
        if changed != 1:
            raise InteractiveSessionError(
                "conflict", f"session {name!r} or this terminal was taken meanwhile."
            )
    except BaseException:
        lease.release()
        raise
    return await _run_launch(
        store,
        row_id=row["id"],
        launch_no=launch_no,
        launch=launch,
        argv=launch.argv(conversation, resume=True),
        cwd=cwd,
        lease=lease,
        conversation=conversation,
        popen=popen,
    )


# ── end ─────────────────────────────────────────────────────────────────────────────────────


def _own_group(pid: int, holder_pid: object, holder_started: object) -> int | None:
    """The process group of *pid* when it is provably the session's own, else None.

    The group is the session's own when it is led by the program itself, or by the recorded
    launcher with its pid still carrying the recorded start time: the job a shell with job
    control makes for ``li session start``. A launcher started without job control (by a
    script or a supervisor) runs in a group led by another process, which holds processes the
    session never started, so that group is not the session's to signal. Neither is the
    caller's own group.
    """
    try:
        group = os.getpgid(pid)
    except OSError:
        return None
    if group <= 1 or group == os.getpgrp():
        return None
    if group == pid:
        return group
    if group == holder_pid and _process_alive(holder_pid, holder_started) is True:
        return group
    return None


def _group_witnesses(pid: int, started: object, group: int | None) -> tuple[tuple[int, float], ...]:
    """The members of *group*, each pinned to its start time, read before SIGTERM.

    The read counts only while the program, with its recorded start time, is in the group
    both before and after it, so every member read belongs to the group judged the
    session's own. A group number is not reused while any process is in it, so a member
    found later in the group with the same start time shows it is still that group, after
    the program has gone too. A process table that cannot be read gives no members.
    """
    if group is None or not isinstance(started, (int, float)) or isinstance(started, bool):
        return ()
    from lionagi.ln._proc import (
        _group_member_identities,
        _pinned_group_identity,
        start_time_matches,
    )

    def program_in_group() -> bool:
        state, member = _pinned_group_identity(pid, group)
        return (
            state == "found"
            and member is not None
            and start_time_matches(member[1], float(started))
        )

    if not program_in_group():
        return ()
    members, _complete = _group_member_identities(group)
    if not program_in_group():
        return ()
    return tuple(members)


def _group_outlived(group: int | None, witnesses: tuple[tuple[int, float], ...]) -> bool:
    """Whether a member read before SIGTERM is still in *group* as the same process."""
    if group is None or not witnesses:
        return False
    from lionagi.ln._proc import _group_has_witness

    return _group_has_witness(group, witnesses)


def _signal(pid: int, signum: int, group: int | None) -> None:
    """Signal *group*, the session's own process group, while the program *pid* is still one
    of its members; otherwise, or without a group, the program alone.

    A group number is not reused while any process is in the group, so a program still in it
    shows that *group* is the one judged the session's own.
    """
    if group is not None:
        try:
            member = os.getpgid(pid) == group
        except OSError:
            member = False
        if member:
            os.killpg(group, signum)
            return
    os.kill(pid, signum)


async def end_session(
    name: str,
    *,
    store: Callable[[], Any] | None = None,
    grace: float = END_GRACE_SECONDS,
) -> dict[str, Any]:
    """Stop live session *name*: SIGTERM, then SIGKILL after *grace* seconds.

    The signals go to the session's process group when that group is provably its own (see
    ``_own_group``), and to the program alone otherwise. The group's members are read before
    SIGTERM, and SIGKILL reaches any of them still in the group once the grace is over, even
    after the program has exited.

    The process is signalled only while its pid still carries the recorded start time. A
    session that had already ended is reported as it is, and one found dead is closed as such.
    A session whose program has already exited, while its launcher records that, is closed
    with the reason ``exited`` and nothing is signalled. A session whose process cannot be
    checked is closed without a signal, with the outcome ``closed_unchecked``: whoever can see
    that process stops it themselves. A session whose process was signalled and could not be
    checked afterwards gets the same outcome, since nothing confirmed that it stopped.
    ``signalled`` says whether a signal was sent.
    """
    from lionagi.ln.concurrency import sleep

    validate_session_name(name)
    store = _store_factory(store)
    async with store() as db:
        row = await get_session(db, name)
        if row["state"] == "ended":
            return {
                "session": row,
                "ended": False,
                "outcome": row.get("end_reason") or "ended",
                "signalled": False,
            }
        if row["state"] == "starting" or row.get("pid") is None:
            raise InteractiveSessionError(
                "conflict", f"session {name!r} is still starting; end it once it runs."
            )
        pid, started = row["pid"], row.get("pid_started")
        holder_pid, holder_started = row.get("holder_pid"), row.get("holder_started")
        alive = _process_alive(pid, started)
        if alive is False:
            # The program has exited and its launcher is recording that: nothing is ended
            # here. The record is closed with the reason the launcher writes, which the
            # launcher's own later write keeps while it adds the exit code.
            await db.execute(
                f"UPDATE {_TABLE} SET ended_at = COALESCE(ended_at, :now), "  # noqa: S608
                "end_reason = COALESCE(end_reason, 'exited'), updated_at = :now "
                "WHERE id = :id AND launch = :launch",
                {"now": time.time(), "id": row["id"], "launch": row["launch"]},
            )
            after = await get_session(db, name)
            return {
                "session": after,
                "ended": False,
                "outcome": after.get("end_reason") or "exited",
                "signalled": False,
            }
        marked = await _write(
            db,
            f"UPDATE {_TABLE} SET end_reason = 'ended', updated_at = :now "  # noqa: S608
            "WHERE id = :id AND launch = :launch AND ended_at IS NULL",
            {"now": time.time(), "id": row["id"], "launch": row["launch"]},
        )
    # None: the pid exists but its start time cannot be read (another user's process, for
    # one), so it is never signalled; the record is closed below and the outcome says so.
    unchecked = bool(marked) and alive is None
    stopping = bool(marked) and alive is True
    signalled = False
    if stopping:
        # The group is judged once, while its leader can still be checked: SIGTERM usually
        # ends the launcher that leads it, and SIGKILL must still reach whatever in the group
        # outlived SIGTERM.
        group = _own_group(pid, holder_pid, holder_started)
        # Read before SIGTERM, so a member that ignores it can still be found and killed
        # once the program itself has exited.
        witnesses = _group_witnesses(pid, started, group)
        try:
            # Checked again just before the signal: the program may have exited, and its pid
            # been taken, while the record was written.
            if _process_alive(pid, started) is True:
                _signal(pid, signal.SIGTERM, group)
                signalled = True
        except PermissionError:
            async with store() as db:
                await db.execute(
                    f"UPDATE {_TABLE} SET end_reason = NULL WHERE id = :id "  # noqa: S608
                    "AND launch = :launch AND ended_at IS NULL AND end_reason = 'ended'",
                    {"id": row["id"], "launch": row["launch"]},
                )
            raise InteractiveSessionError(
                "conflict", f"session {name!r} (pid {pid}) belongs to another user."
            ) from None
        except ProcessLookupError:
            pass
        # The grace covers the group: the wait goes on while the program runs, or while a
        # member read before SIGTERM is still in the group after the program has exited.
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            running = _process_alive(pid, started)
            if running is None or not (running or _group_outlived(group, witnesses)):
                break
            await sleep(0.1)
        running = _process_alive(pid, started)
        killed = False
        if running:
            try:
                _signal(pid, signal.SIGKILL, group)
                killed = True
            except (ProcessLookupError, PermissionError):
                pass
        if running is not None and witnesses and group is not None:
            # Whatever in the group outlived SIGTERM, the program gone or not: sent only
            # while a member read before SIGTERM shows the group number is still its own.
            from lionagi.ln._proc import signal_group_if_witnessed

            killed = signal_group_if_witnessed(group, witnesses, signal.SIGKILL) or killed
        if killed:
            while _process_alive(pid, started) and time.monotonic() < deadline + grace:
                await sleep(0.1)
    async with store() as db:
        final = _process_alive(pid, started)
        if stopping and final is None:
            # The process table could not be read once the stop began, so the wait ended
            # and SIGKILL was not sent: nothing confirmed that the program stopped.
            unchecked = True
        if not final:
            await db.execute(
                f"UPDATE {_TABLE} SET ended_at = COALESCE(ended_at, :now), "  # noqa: S608
                "end_reason = COALESCE(end_reason, 'ended'), updated_at = :now "
                "WHERE id = :id AND launch = :launch",
                {"now": time.time(), "id": row["id"], "launch": row["launch"]},
            )
        after = await get_session(db, name)
    ended = after["state"] == "ended"
    if not ended:
        outcome = "still_running"
    else:
        outcome = "closed_unchecked" if unchecked else "ended"
    return {"session": after, "ended": ended, "outcome": outcome, "signalled": signalled}
