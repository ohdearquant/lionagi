"""Where a backend's key comes from (ADR-0157 D5): a credential provider the application or host
supplies, asked once per call.

A provider is any callable taking no arguments that returns a `Key`, or a string holding the key, or
an awaitable of either. The backend asks it before each call, checks what comes back against the
request header's form, and keeps the value on the request header alone: never an envelope, an error
or a record. A `Key` may name the account it belongs to; the backend records that name on the call's
envelope, so the host can attribute the call's cost. Which account a run uses, and any budget on it,
is the host's to decide (ADR-0147 D5): a backend holds no pool and no ledger.

Two providers come with the package. `Environment` reads one environment variable and is each
backend's default. `Keychain` reads one item from the macOS keychain with the system's own tool, off the
event loop.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import re
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

__all__ = (
    "CredentialError",
    "CredentialProvider",
    "Environment",
    "Key",
    "Keychain",
    "LABEL",
    "ask",
    "named",
)

SECURITY = "/usr/bin/security"  # the system's keychain tool, by its absolute path
# an account's name rides the keychain tool's argv and every envelope, so one outside this form, or
# holding a provider key's documented stem in any case, is refused by rule and never echoed; it opens
# with neither '-' nor '.', so it never reads as one of the tool's options or a hidden name
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}")
_STEMS = ("sk-ant", "sk-or")
LABEL = (
    "an account's name is letters, digits, '.', '_' and '-', at most 64 of them, opening with a "
    "letter, a digit or '_', never holding 'sk-ant' or 'sk-or' in any case"
)


class CredentialError(RuntimeError):
    """A provider could not hand over a key. The text names the source, never a value: a backend copies
    a provider's own `CredentialError` into the call's envelope as written, with no key yet to redact
    it of, so a provider of its own raises it the same way."""


def named(name: object) -> bool:
    """Whether *name* is in the account label form and holds no key's stem."""
    return (
        isinstance(name, str)
        and bool(_NAME.fullmatch(name))
        and not any(stem in name.lower() for stem in _STEMS)
    )


@dataclass(frozen=True)
class Key:
    """A key, the account it belongs to when the provider names one, and where it came from.

    `source` names the place the key was read from, for an error about its form; it never holds the
    value. The value is left out of the representation."""

    value: str = field(repr=False)
    account: str | None = None
    source: str = "the key the credential provider returned"

    def __post_init__(self) -> None:
        if not isinstance(self.value, str):
            raise CredentialError("a key is a string")
        if self.account is not None and not named(self.account):
            raise CredentialError(LABEL)


CredentialProvider = Callable[[], Key | str | Awaitable[Key | str]]


async def ask(provider: CredentialProvider) -> Key:
    """The provider's key for one call. A string is a key with no account. What is not a key is refused
    by its type, and an account outside the label form is refused before any envelope could carry it."""
    got = provider()
    if inspect.isawaitable(got):
        got = await got
    if isinstance(got, str):
        got = Key(got)
    if not isinstance(got, Key):
        raise CredentialError(
            f"a credential provider returns a Key or a string, not {type(got).__name__}"
        )
    # checked again here: a Key is frozen, and still one can be built around its own check
    if got.account is not None and not named(got.account):
        raise CredentialError(LABEL)
    return got


@dataclass(frozen=True)
class Environment:
    """The key in one environment variable, read at each call so a changed value is the next call's."""

    variable: str

    def __call__(self) -> Key:
        value = os.environ.get(self.variable)
        if not value:
            raise CredentialError(f"{self.variable}: not in the environment")
        return Key(value, source=f"{self.variable} in the environment")


@dataclass(frozen=True)
class _Default(Environment):
    """A provider's own variable, for a backend that was given no credentials. Its key is for *home*, the
    provider's address: a url set or copied in afterwards is another."""

    home: str

    def strays(self, url: str) -> bool:
        return url != self.home


@dataclass(frozen=True)
class Keychain:
    """The macOS keychain item of *service* under *account*, read with the system tool at its absolute
    path. Both names are checked against the label form when the provider is made, before either can
    ride the tool's arguments. The item's value is read as stored: the tool prints it and one newline,
    and a byte outside ASCII becomes a character the header form refuses, so no byte of it is named."""

    service: str
    account: str

    def __post_init__(self) -> None:
        if not (named(self.service) and named(self.account)):
            raise ValueError(LABEL)

    async def __call__(self) -> Key:
        """The item, read in a worker thread so the tool's run, up to its 10 s timeout, never holds the
        event loop. Read at each call, as `Environment` reads its variable: a rotated item, or one a
        backend refused for its form and then corrected, is the next call's key, never a kept one."""
        return await asyncio.to_thread(self._read)

    def _read(self) -> Key:
        try:
            out = subprocess.run(  # noqa: S603 - a fixed argv; both names are checked when made
                [SECURITY, "find-generic-password", "-a", self.account, "-s", self.service, "-w"],
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            out = None
        if out is None or out.returncode or not out.stdout.strip():
            raise CredentialError(
                f"account {self.account!r} has no keychain item under {self.service}"
            )
        value = out.stdout.removesuffix(b"\n").decode("ascii", errors="replace")
        return Key(
            value, account=self.account, source=f"the keychain item of account {self.account!r}"
        )
