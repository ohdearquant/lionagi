# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Whether a CLI provider's signed-in account lists the model a run is about to use.

`li agent` asks before the provider child starts. The answer is one of three:

- ``available``: the account's own model list, read now, names the model.
- ``unavailable``: that list, read now for the account, does not name it. The run is refused.
- ``unknown``: there is no list to trust. The run goes ahead and the launch says so.

Codex: ``codex debug models`` under the run's ``CODEX_HOME``. Signed in, the CLI fetches the list
for the home's identity and rewrites ``models_cache.json`` there; with no sign-in it answers from
a list bundled with the binary, with exit 0 all the same (measured on codex-cli 0.173.0: the
bundled list held models the account's did not, and lacked one it had). So the list counts only
when the home holds ``auth.json`` and the cache's ``fetched_at`` falls within the call;
anything else is unknown. A model the list marks hidden is still listed, so it is available.
That list is the sign-in's own, so it decides only for a run whose model goes to the sign-in's
provider (``openai``). The provider is resolved the way codex resolves it: ``--oss``; else the
active profile's ``model_provider`` (the profile ``-p`` names, else the root ``profile`` key),
then the root ``model_provider``, with the run's ``-c`` overrides (where a config profile named
as the model also lands) laid over the home config at any depth. A run sent to another provider
is unknown and the CLI is not asked: the account's list says nothing about a model served on
another provider's key.
The listing runs as a plain child of this process with the run's environment, outside the run's
sandbox: it writes the cache into the account's home and fetches over the network, which a
confined child may not do, and it carries no prompt.
One codex listing runs per home at a time, and its answer is shared for ``_SHARED_INTERVAL``
seconds from the end of the check that made it (ADR-0041 Amendment 13 D6). A check holds an
exclusive lock on a file under ``LIONAGI_HOME/model-lists`` named for the resolved home, reads
the record a check of that home left beside it, and lists only when there is no record of the
interval. The record holds the list that check fetched, which passed the test above when it was
taken, or the reason it had none; an unknown answer is shared too, so a listing that stalls
costs one timeout per home and interval. A shared answer says how old it is. Where the lock or
the record cannot be had, the check lists on its own, and so it does when the directory is a link
or is not the current user's alone, or the lock is not a regular file of theirs alone. The
directory is checked as it is opened and used through that one descriptor, so a later rename of
its entry does not move where the check reads or writes. The directory is created for its owner
alone, a record is written ``0600`` without following a link, and a record that is not a
regular file of the current user's that no one else may read or write is ignored.

Antigravity: ``agy models`` as the run's account under its child policy (``_probe_agy_model``),
whose answer and reason are passed on as they are.

Claude Code: the CLI has no command that lists an account's models, so always unknown.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import signal
import stat
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

__all__ = ("ModelAvailability", "check_model_availability")

Availability = Literal["available", "unavailable", "unknown"]

_LISTING_TIMEOUT = 20.0
_LISTING_MAX_BYTES = 4 * 1024 * 1024
_CACHE_MAX_BYTES = 4 * 1024 * 1024
_CODEX_CACHE_FILE = "models_cache.json"
_CODEX_AUTH_FILE = "auth.json"
# The model provider a codex sign-in serves, and codex's own default.
_CODEX_ACCOUNT_PROVIDER = "openai"
# RFC 3339 with any number of fraction digits (codex-cli 0.173.0 writes six, then Z). The fraction
# is kept to the microsecond; a stamp with none stands for the start of its second, the earliest
# instant it can mean, so a cache written in the second the check began is not taken as fetched
# during it.
_TIMESTAMP = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})")
# A config key no table sets.
_UNSET = object()
# How long one check's answer for a codex home serves the checks after it, from its end.
_SHARED_INTERVAL = 60.0
# Where the shared answers and their locks live, under LIONAGI_HOME.
_SHARED_DIR = "model-lists"
# A check waits for another check of the same home at most the listing timeout and this.
_LOCK_GRACE = 5.0
_LOCK_POLL = 0.1
# How often the lock is opened before the check goes on without it. When several processes create one
# file at the same moment relative to a directory's descriptor, macOS answers all but one of them
# that there is no such file; the file is there at the next try.
_LOCK_OPENS = 5
_RECORD_MAX_BYTES = 4 * 1024 * 1024
# The longest reason a shared record may carry into a run's answer.
_RECORD_REASON_MAX_CHARS = 2000
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# The shared directory is opened once, refusing a link at its own name, and the files in it are
# reached through that descriptor. Where a file cannot be opened relative to a directory,
# each check lists on its own. os.replace takes dir_fd wherever os.rename does (both call
# renameat), but os.supports_dir_fd names only os.rename.
_SHARED_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW
_SHARE_THROUGH_DESCRIPTOR = (
    hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and {os.open, os.rename, os.unlink} <= os.supports_dir_fd
)
# The permission bits of the group and of others: a shared directory, lock or record has none.
_GROUP_AND_OTHER_BITS = 0o077
# Opening a record never waits, so a FIFO planted in its place cannot stall the check.
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
# The settings of a codex request that choose its model provider: the ones the check reads.
_CODEX_REQUEST_KEYS = ("config_overrides", "profile", "oss")


@dataclass(frozen=True)
class ModelAvailability:
    """One model's answer for one account, with the reason in words."""

    model: str
    availability: Availability
    reason: str


async def check_model_availability(
    provider: str,
    model: str,
    *,
    env: Mapping[str, str] | None = None,
    profile: Mapping[str, Any] | None = None,
    codex_request: Mapping[str, Any] | None = None,
) -> ModelAvailability | None:
    """Ask *provider*'s CLI whether the account the run will use lists *model*.

    *model* is the name the CLI is handed. *env* is the whole environment the run's child gets,
    or None for this process's own. *profile* is what the Antigravity probe reads (``account``,
    ``codex_home``, ``deny_read``, ``workload``, ``confinement``, ``yolo``, ``bypass``). *codex_request* holds the
    codex request settings that choose a model provider (``config_overrides``, ``profile``,
    ``oss``), as the run's endpoint carries them; ``_codex_check_request`` takes them from a
    request's settings. None for a provider that is not a CLI with a signed-in account. A
    configuration refusal from the Antigravity probe is raised; every other failure to read a
    list is an unknown answer.
    """
    from lionagi.service.connections.registry import EndpointRegistry
    from lionhub.providers.model_spec import (
        _CLAUDE_PROVIDER_NAMES,
        PROVIDERS_EFFORT_VIA_MODEL_NAME,
    )

    canonical = EndpointRegistry.canonical_provider(provider)
    if canonical == "codex":
        return await _codex_availability(model, env, codex_request)
    if canonical in PROVIDERS_EFFORT_VIA_MODEL_NAME:
        from lionhub.providers.google.gemini_code import _probe_agy_model

        return await _probe_agy_model(model, dict(profile or {}))
    if canonical in _CLAUDE_PROVIDER_NAMES:
        return ModelAvailability(
            model, "unknown", "the Claude Code CLI has no command that lists an account's models"
        )
    return None


def _codex_check_request(settings: Mapping[str, Any] | None) -> dict[str, Any]:
    """The settings of a codex request that the check reads, taken from *settings* (the
    request's own, as its endpoint carries them), each None where *settings* leaves it out."""
    return {key: (settings or {}).get(key) for key in _CODEX_REQUEST_KEYS}


async def _codex_availability(
    model: str, env: Mapping[str, str] | None, request: Mapping[str, Any] | None
) -> ModelAvailability:
    from lionagi._errors import ConfigurationError
    from lionhub.providers._child_environment import select_codex_login
    from lionhub.providers._cli_subprocess import command_env
    from lionhub.providers.openai import codex as codex_module
    from lionhub.providers.openai._codex_profile import codex_home_for_env

    def unknown(reason: str) -> ModelAvailability:
        return ModelAvailability(model, "unknown", reason)

    cli = codex_module.CODEX_CLI
    if not cli:
        return unknown("the codex CLI was not found")
    try:
        child_env = command_env(env, select_codex_login)
    except ConfigurationError as exc:
        return unknown(f"the environment for the check could not be built ({exc})")
    try:
        home = codex_home_for_env(child_env)
    except Exception as exc:  # noqa: BLE001 - the run's own launch reports a bad home
        return unknown(f"the codex home could not be resolved ({exc})")
    try:
        routed = _codex_model_provider(home, request or {})
    except ValueError as exc:
        return unknown(f"the run's model provider could not be read ({exc})")
    except Exception as exc:  # noqa: BLE001 - a config read that fails another way leaves the run unverified
        return unknown(
            f"the run's model provider could not be read ({type(exc).__name__} while its "
            "config was read)"
        )
    if routed != _CODEX_ACCOUNT_PROVIDER:
        return unknown(
            f"the run's codex config sends the model to the model provider {routed!r}, not to "
            "the account's own sign-in, so the account's model list does not cover it"
        )
    if not (home / _CODEX_AUTH_FILE).is_file():
        return unknown(
            "the codex home holds no sign-in, so the CLI would answer from the model list "
            "bundled with it"
        )
    listing, age = await _shared_codex_listing(cli, home, child_env)
    if age is None:
        if listing.slugs is None:
            return unknown(listing.reason)
        if model in listing.slugs:
            return ModelAvailability(model, "available", "the account's model list names it")
        return ModelAvailability(
            model,
            "unavailable",
            f"the account's model list, fetched now, names {len(listing.slugs)} models and not "
            "this one",
        )
    earlier = f"{age:.0f}s earlier by another run's check of this account"
    if listing.slugs is None:
        return unknown(f"{listing.reason} (the answer of a check made {earlier})")
    if model in listing.slugs:
        return ModelAvailability(
            model, "available", f"the account's model list, fetched {earlier}, names it"
        )
    return ModelAvailability(
        model,
        "unavailable",
        f"the account's model list, fetched {earlier}, names {len(listing.slugs)} models and "
        f"not {model!r}",
    )


@dataclass(frozen=True)
class _Listing:
    """One check's reading of a codex home's model list: the slugs fetched during the check, or
    the reason there are none, and when the check ended, in seconds since the epoch."""

    finished: float
    slugs: frozenset[str] | None = None
    reason: str = ""


async def _list_codex_home(cli: str, home: Path, env: Mapping[str, str]) -> _Listing:
    """Run ``codex debug models`` for *home* and keep its list only if the CLI fetched it during
    this call."""

    def none(reason: str) -> _Listing:
        return _Listing(time.time(), reason=reason)

    started = datetime.now(UTC)
    try:
        code, output = await _run_listing([cli, "debug", "models"], env)
    except TimeoutError:
        return none(f"codex debug models did not answer within {_LISTING_TIMEOUT:.0f}s")
    except (OSError, ValueError) as exc:
        return none(f"codex debug models could not be run or read ({exc})")
    finished = datetime.now(UTC)
    if code != 0:
        return none(f"codex debug models exited {code}")
    fetched = _cache_fetched_at(home / _CODEX_CACHE_FILE)
    if fetched is None or fetched < started:
        return none(
            "the CLI did not fetch the account's model list during the check (its model "
            "cache was not rewritten), so its answer may be the list bundled with it"
        )
    if fetched > finished:
        return none(
            "the account's model cache is stamped after the check ended, so it does not show "
            "a fetch made during the check, and the CLI's answer may be the list bundled with it"
        )
    slugs = _listed_slugs(output)
    if slugs is None:
        return none("codex debug models printed no model list of the expected shape")
    return _Listing(finished.timestamp(), slugs=slugs)


async def _shared_codex_listing(
    cli: str, home: Path, env: Mapping[str, str]
) -> tuple[_Listing, float | None]:
    """*home*'s model list as this check reads it, or as a check of the same home read it within
    ``_SHARED_INTERVAL`` seconds, with that record's age in seconds (None when this check listed).

    The check holds an exclusive lock on ``LIONAGI_HOME/model-lists/<sha256 of the resolved
    home>.lock`` while it reads the record beside it and, when there is no record of the
    interval, lists and writes one, so one listing per home runs at a time. A check that waits
    longer than the listing timeout and ``_LOCK_GRACE`` for the lock answers without a list.
    The directory is opened once, refusing a link at its own name, and checked as opened; the
    lock, the record and the record's temporary file are reached through that descriptor, so
    renaming the directory's entry afterwards does not move them. Where the platform has no
    ``fcntl`` or cannot open a file relative to a directory, the directory is not a directory
    of the current user's that no one else may use, the lock is not a regular file of theirs
    that no one else may read or write, or the directory, the lock or the record cannot be had,
    it lists on its own.
    """
    try:
        import fcntl
    except ImportError:
        return await _list_codex_home(cli, home, env), None
    if not _SHARE_THROUGH_DESCRIPTOR:
        return await _list_codex_home(cli, home, env), None

    from lionagi import _paths

    try:
        resolved = str(home.resolve())
        name = hashlib.sha256(resolved.encode("utf-8", "surrogateescape")).hexdigest()
        opened = _open_shared(Path(_paths.LIONAGI_HOME) / _SHARED_DIR, name)
    except (OSError, RuntimeError):
        opened = None
    if opened is None:
        return await _list_codex_home(cli, home, env), None
    directory_fd, fd = opened
    try:
        waited = _LISTING_TIMEOUT + _LOCK_GRACE
        deadline = time.monotonic() + waited
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return _Listing(
                        time.time(),
                        reason=(
                            "another run's check of this account's model list did not finish "
                            f"within {waited:.0f}s"
                        ),
                    ), None
                await asyncio.sleep(_LOCK_POLL)
            except OSError:
                return await _list_codex_home(cli, home, env), None
        record = Path(f"{name}.json")
        now = time.time()
        shared = _read_shared_listing(record, resolved, now, dir_fd=directory_fd)
        if shared is not None:
            return shared, now - shared.finished
        listing = await _list_codex_home(cli, home, env)
        _write_shared_listing(record, resolved, listing, dir_fd=directory_fd)
        return listing, None
    finally:
        # Closing the lock's descriptor releases the lock.
        try:
            os.close(fd)
        finally:
            os.close(directory_fd)


def _open_shared(directory: Path, name: str) -> tuple[int, int] | None:
    """*directory* and the lock *name* names in it, as open descriptors, or None when either is
    not the current user's alone. The directory is created if it is missing, opened with a link
    at its own name refused, and checked as opened; the lock is opened through it. An OSError
    is raised."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.ExitStack() as opened:
        directory_fd = os.open(directory, _SHARED_DIR_FLAGS)
        opened.callback(os.close, directory_fd)
        if not _private_directory(os.fstat(directory_fd)):
            return None
        for left in reversed(range(_LOCK_OPENS)):
            try:
                lock_fd = os.open(
                    f"{name}.lock", os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600, dir_fd=directory_fd
                )
                break
            except FileNotFoundError:
                if not left:
                    raise
        opened.callback(os.close, lock_fd)
        if not _private_file(os.fstat(lock_fd)):
            return None
        opened.pop_all()
        return directory_fd, lock_fd


def _read_shared_listing(
    path: Path, home: str, now: float, *, dir_fd: int | None = None
) -> _Listing | None:
    """The listing recorded at *path* (relative to *dir_fd* when one is given) for *home*, or
    None when there is none to use: unreadable, a link, not a regular file of the current user's
    that no one else may read or write, of another shape, for another home, stamped after *now*,
    older than the interval, or with a reason longer than ``_RECORD_REASON_MAX_CHARS``."""
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        try:
            if not _private_file(os.fstat(handle.fileno())):
                return None
            data = handle.read(_RECORD_MAX_BYTES + 1)
        except OSError:
            return None
    if len(data) > _RECORD_MAX_BYTES:
        return None
    try:
        record = json.loads(data)
    except (ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or record.get("version") != 1 or record.get("home") != home:
        return None
    finished = record.get("finished")
    if isinstance(finished, bool) or not isinstance(finished, (int, float)):
        return None
    try:
        finished = float(finished)
    except OverflowError:
        return None
    if not math.isfinite(finished) or not 0 <= now - finished <= _SHARED_INTERVAL:
        return None
    slugs, reason = record.get("slugs"), record.get("reason")
    if slugs is not None:
        if reason is not None or not isinstance(slugs, list) or not slugs:
            return None
        if not all(isinstance(slug, str) and slug.strip() for slug in slugs):
            return None
        return _Listing(float(finished), slugs=frozenset(slugs))
    if isinstance(reason, str) and reason and len(reason) <= _RECORD_REASON_MAX_CHARS:
        return _Listing(float(finished), reason=reason)
    return None


def _private_directory(info: os.stat_result) -> bool:
    """Whether *info* is a directory, not a link, that the current user owns and no one else
    may read, write or enter."""
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & _GROUP_AND_OTHER_BITS:
        return False
    getuid = getattr(os, "getuid", None)
    return getuid is None or info.st_uid == getuid()


def _private_file(info: os.stat_result) -> bool:
    """Whether *info* is a regular file the current user owns and no one else may read or write."""
    if not stat.S_ISREG(info.st_mode) or info.st_mode & _GROUP_AND_OTHER_BITS:
        return False
    getuid = getattr(os, "getuid", None)
    return getuid is None or info.st_uid == getuid()


def _write_shared_listing(
    path: Path, home: str, listing: _Listing, *, dir_fd: int | None = None
) -> None:
    """Record *listing* for *home* at *path* (relative to *dir_fd* when one is given), whole or
    not at all; a write that fails is left out, and the next check lists again."""
    record = {
        "version": 1,
        "home": home,
        "finished": listing.finished,
        "slugs": sorted(listing.slugs) if listing.slugs is not None else None,
        # A reason is cut to the length a reader takes, so a long one is still shared.
        "reason": (
            None if listing.slugs is not None else (listing.reason or "")[:_RECORD_REASON_MAX_CHARS]
        ),
    }
    partial = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    try:
        fd = os.open(
            partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=dir_fd
        )
    except OSError:
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(record))
        os.replace(partial, path, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(partial, dir_fd=dir_fd)


def _codex_model_provider(home: Path, request: Mapping[str, Any]) -> str:
    """The model provider a codex run sends its model to, resolved the way codex resolves it.

    ``--oss`` decides first. Otherwise the run's ``-c`` overrides, read as codex reads them
    (split at every dot, then as TOML dotted keys), are laid over the home config; the active
    profile is the one ``-p`` names, else the root ``profile`` key; that profile's
    ``model_provider`` replaces the root one; with neither set it is codex's default. The
    answer is taken both with and without the home config, because a run may ignore that file,
    and a provider other than the sign-in's in either one is returned, so reading the file can
    only turn an answer into unknown. ValueError when the overrides are not a table of plain
    values, when a root ``profile`` key is not text, or when the home config cannot be read.
    """
    from lionhub.providers._cli_subprocess import reveal_redacted
    from lionhub.providers.openai._codex_profile import _read_codex_config
    from lionhub.providers.openai.codex import _command_line_layers, _override_pairs

    if request.get("oss"):
        return "oss"
    overrides = reveal_redacted(request.get("config_overrides"))
    if overrides is not None and not isinstance(overrides, Mapping):
        raise ValueError(f"its config overrides are a {type(overrides).__name__}, not a table")
    try:
        pairs = _override_pairs(overrides)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"its config overrides cannot be read: {exc}") from None
    layers = _command_line_layers(SimpleNamespace(overrides=pairs)) if pairs else []
    home_config = _read_codex_config(home / "config.toml") or {}
    profile = request.get("profile")
    selected = profile if isinstance(profile, str) and profile else None
    answers = {
        _resolved_provider(layers, selected),
        _resolved_provider([*layers, home_config], selected),
    }
    others = sorted(answers - {_CODEX_ACCOUNT_PROVIDER})
    return others[0] if others else _CODEX_ACCOUNT_PROVIDER


def _resolved_provider(tables: list[Mapping[str, Any]], selected: str | None) -> str:
    """The model provider *tables*, highest first, choose: the active profile's
    ``model_provider`` (the profile *selected* by ``-p``, else the root ``profile`` key), then
    the root ``model_provider``, then codex's default."""
    profile = selected if selected is not None else _setting(tables, ("profile",))
    if isinstance(profile, str):
        value = _setting(tables, ("profiles", profile, "model_provider"))
        if value is not _UNSET:
            return _provider_name(value)
    elif profile is not _UNSET:
        raise ValueError(f"its root profile key is of type {type(profile).__name__}, not a name")
    value = _setting(tables, ("model_provider",))
    return _CODEX_ACCOUNT_PROVIDER if value is _UNSET else _provider_name(value)


def _setting(tables: list[Mapping[str, Any]], path: tuple[str, ...]) -> Any:
    """The value at *path* in the first of *tables* that sets it, or ``_UNSET``."""
    for table in tables:
        node: Any = table
        for part in path:
            if not isinstance(node, Mapping) or part not in node:
                break
            node = node[part]
        else:
            return node
    return _UNSET


def _provider_name(value: Any) -> str:
    """A ``model_provider`` value as the reason names it: a value that is not text is named by
    its type, so its content is not echoed."""
    return value if isinstance(value, str) else f"<a value of type {type(value).__name__}>"


async def _run_listing(argv: list[str], env: Mapping[str, str]) -> tuple[int, bytes]:
    """Run *argv* with nothing on its input: its exit code and what it printed, within
    ``_LISTING_TIMEOUT`` and ``_LISTING_MAX_BYTES``. Its process group is killed on the way out
    if it is still running."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=dict(env),
        start_new_session=True,
    )
    try:
        async with asyncio.timeout(_LISTING_TIMEOUT):
            assert proc.stdout is not None
            output = bytearray()
            while chunk := await proc.stdout.read(65536):
                output.extend(chunk)
                if len(output) > _LISTING_MAX_BYTES:
                    raise ValueError(f"the listing passed {_LISTING_MAX_BYTES:,} bytes")
            return await proc.wait(), bytes(output)
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()


def _listed_slugs(output: bytes) -> frozenset[str] | None:
    """The slugs of a ``{"models": [{"slug": ...}, ...]}`` listing, or None for any other
    output, an empty list included."""
    try:
        report = json.loads(output)
    except (ValueError, RecursionError):
        return None
    rows = report.get("models") if isinstance(report, dict) else None
    if not isinstance(rows, list) or not rows:
        return None
    slugs = set()
    for row in rows:
        slug = row.get("slug") if isinstance(row, dict) else None
        if not isinstance(slug, str) or not slug.strip():
            return None
        slugs.add(slug)
    return frozenset(slugs)


def _cache_fetched_at(path: Path) -> datetime | None:
    """The ``fetched_at`` of a codex model cache, to the microsecond, or None if it cannot be
    read."""
    try:
        with path.open("rb") as handle:
            data = handle.read(_CACHE_MAX_BYTES + 1)
    except OSError:
        return None
    if len(data) > _CACHE_MAX_BYTES:
        return None
    try:
        cache = json.loads(data)
    except (ValueError, RecursionError):
        return None
    stamp = cache.get("fetched_at") if isinstance(cache, dict) else None
    if not isinstance(stamp, str):
        return None
    match = _TIMESTAMP.fullmatch(stamp.strip())
    if match is None:
        return None
    whole, fraction, offset = match.groups()
    micro = (fraction or "")[:6].ljust(6, "0")
    try:
        return datetime.fromisoformat(f"{whole}.{micro}" + ("+00:00" if offset == "Z" else offset))
    except ValueError:
        return None
