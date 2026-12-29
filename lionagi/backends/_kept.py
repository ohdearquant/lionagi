"""What a check of a command-line program found, for every process of this user, kept a day (ADR-0157
Amendment 9).

The result is a file in `checks`, a directory of the lionagi home (`LIONAGI_HOME`, else `~/.lionagi`)
that only this user can open. The file is named by a digest of everything the check depended on and
holds when it was made and, for a refusal, why: nothing else of what the check saw.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

__all__ = ("KEPT_S", "NotKeptError", "once")

KEPT_S = (
    24 * 3600.0
)  # a provider can offer an account another tool with no new release of its program
_now = time.time


class NotKeptError(RuntimeError):
    """The check was not made: its result has no safe place, or another process's took too long."""


async def once(
    program: str, depends: Any, check: Callable[[Path], Awaitable[str | None]], *, wait: float
) -> tuple[float, str | None]:
    """Until when `program` is accepted, by `time.time`, or why it is refused. `check` answers None for
    a program it accepts and the reason for one it refuses; what it raises is no result and is raised
    here. It is handed the directory of the results, where it may work.

    One check of a program runs at a time, whichever process asked for it. One that was waiting takes
    the result of the check it waited for, a refusal too, when that was for the same `depends`; one that
    comes later makes a refused check again, so what was refused can be put right. The wait ends after
    `wait` seconds."""
    folder = _folder()
    digest = hashlib.sha256(json.dumps(depends, sort_keys=True).encode()).hexdigest()
    kept = folder / f"{program}-{digest}.json"
    asked = _now()
    at, refused = _read(kept)
    if at is None or refused is not None:
        async with _alone(folder / f"{program}.lock", wait):
            at, refused = _read(kept)
            if at is None or (refused is not None and at < asked):
                refused = await check(folder)
                at = _now()
                _write(kept, at, refused)
                _forget(folder, program)
    return at + KEPT_S, refused


def _folder() -> Path:
    # the home is read here and not from `lionagi._paths`: a backend imports the runtime and the
    # backends and nothing else of lionagi (ADR-0157 D1)
    home = Path(os.environ.get("LIONAGI_HOME") or Path.home() / ".lionagi").expanduser()
    if not home.is_absolute():
        raise NotKeptError(
            f"LIONAGI_HOME is {str(home)!r}, a relative path: a result read from the working "
            "directory could be anyone's. Set it to an absolute path, or unset it"
        )
    folder = home / "checks"
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = folder.stat()
        if st.st_uid == os.getuid() and st.st_mode & 0o077 and not st.st_mode & 0o022:
            folder.chmod(0o700)  # it was there before, and others could read it
    except OSError as e:
        raise NotKeptError(
            f"its result cannot be kept in {folder}: {e.strerror}. Set LIONAGI_HOME to a directory "
            "that can be written"
        ) from None
    if st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise NotKeptError(
            f"its result cannot be kept in {folder}: another user owns it or can write there"
        )
    return folder


def _read(kept: Path) -> tuple[float | None, str | None]:
    """When the check was made and why it refused; no time for a result that is missing, unreadable, a
    day old, or from a time to come."""
    try:
        result = json.loads(kept.read_text(encoding="utf-8"))
        at, refused = result["at"], result["refused"]
    except (OSError, ValueError, TypeError, KeyError):
        return None, None
    if type(at) is not float or not (refused is None or isinstance(refused, str)):
        return None, None
    return (at, refused) if at <= _now() < at + KEPT_S else (None, None)


def _write(kept: Path, at: float, refused: str | None) -> None:
    """Put whole in one step, so a reader finds this result or the one before it."""
    draft = kept.with_name(f"{kept.name}.{uuid.uuid4().hex}")
    try:
        fd = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"at": at, "refused": refused}, f)
        os.replace(draft, kept)
    except OSError as e:
        draft.unlink(missing_ok=True)
        raise NotKeptError(f"its result cannot be kept in {kept.parent}: {e.strerror}") from None


def _forget(folder: Path, program: str) -> None:
    """Remove the results of `program` that no longer count."""
    for old in folder.glob(f"{program}-*.json*"):
        with contextlib.suppress(OSError):
            if _now() - old.stat().st_mtime >= KEPT_S:
                old.unlink()


@contextlib.asynccontextmanager
async def _alone(lock: Path, wait: float) -> AsyncIterator[None]:
    """Hold `lock` against every other process, and every other task of this one. The system lets it go
    with the process that holds it, however that ends."""
    import fcntl  # here, so the package can be imported on a system without it

    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        end = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise NotKeptError(
                        f"another process has been checking it for over {wait:g}s; try again"
                    ) from None
                await asyncio.sleep(0.05)
        yield
    finally:
        os.close(fd)
