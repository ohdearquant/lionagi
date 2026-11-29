# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Antigravity CLI (`agy`) backend for the `gemini-code` / `gemini-cli` provider — see docs/internals/runtime.md."""

from __future__ import annotations

import contextlib
import logging
import math
import os
import re
from collections.abc import AsyncIterator, Callable
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from lionagi import ln
from lionagi._errors import ConfigurationError
from lionagi._provider_errors import (
    ProviderTeardownError,
    classify_provider_error,
)
from lionagi.libs.path_safety import check_paths_safe, contain_paths_in_root
from lionagi.ln.concurrency import current_time
from lionagi.ln.concurrency.utils import maybe_await
from lionagi.service.connections.agentic_endpoint import AgenticEndpoint
from lionagi.service.connections.endpoint_config import EndpointConfig
from lionagi.service.types.cli_session import CLISession
from lionagi.service.types.stream_chunk import StreamChunk
from lionagi.utils import to_dict
from lionhub.providers._agentic_handlers import AgenticHandlersMixin
from lionhub.providers._cli_subprocess import (
    GEMINI_AUTH_ENV,
    _resolve_cli_path,
    discover_cli,
    ndjson_from_cli,
    print_readable,
    resolve_cli_workspace,
    validate_message_prompt,
)
from lionhub.providers._subagent_admission import DEFAULT_WORKLOAD, SubagentWorkload
from lionhub.providers.model_spec import _clamp_gemini_effort

# CONTEXT_WINDOWS is defined in ._config and re-exported here.
from ._config import GEMINI_CODE_CONTEXT_WINDOWS as CONTEXT_WINDOWS  # noqa: F401
from ._config import GeminiCodeConfigs


def _resolve_agy_binary() -> str | None:
    found, path = discover_cli("agy")
    if found:
        return path
    # agy installs to ~/.local/bin, which service contexts (launchd, cron)
    # often lack on PATH even though login shells have it.
    fallback = os.path.expanduser("~/.local/bin/agy")
    if os.path.isfile(fallback) and os.access(fallback, os.X_OK):
        return fallback
    return None


AGY_CLI = _resolve_agy_binary()
HAS_AGY = AGY_CLI is not None

#: Directories the Antigravity CLI writes its own state to: conversations, caches and refreshed
#: login. The rest of ``~/.gemini`` (the login and account files, settings) stays read-only.
_AGY_STATE_DIRS: tuple[str, ...] = ("~/.gemini/antigravity-cli",)

#: Entries of the child sandbox's unreadable list that the Antigravity CLI must read to sign in.
#: Every other entry stays unreadable to it.
_AGY_SIGN_IN_READS: frozenset[str] = frozenset()

#: The login keychain folder. ``/usr/bin/security`` reads its metadata before it asks the
#: keychain service, so with ``child_sandbox.agy_keychain`` the agy policy leaves it readable: an
#: unreadable-list entry of the settings that names it, or a file in it, is left out of that policy
#: alone. An agent profile's ``deny_read`` entry for it still holds.
_AGY_KEYCHAIN_DIR = "~/Library/Keychains"

#: What agy reports when it cannot sign in. agy 1.5.19 keeps its sign-in in the macOS login
#: keychain and reads it through ``/usr/bin/security``. The sandbox gives agy the keychain
#: service, and read of ``_AGY_KEYCHAIN_DIR``, only with ``child_sandbox.agy_keychain``, so
#: without it agy cannot read a sign-in made at the console, and signing in again or retrying does
#: not change that.
_AGY_SIGN_IN_FAILED = re.compile(r"authentication\s+failed\s+or\s+timed\s+out", re.IGNORECASE)
_AGY_KEYCHAIN_SIGN_IN = (
    "agy reads its sign-in from the macOS login keychain through /usr/bin/security, and the "
    "sandbox lionagi runs it in keeps the keychain service out of its reach, so signing in again "
    "does not help. To let it in, set `child_sandbox: {agy_keychain: true}` in "
    "~/.lionagi/settings.yaml; agy can then read ~/Library/Keychains, even where "
    "child_sandbox.deny_read names it, and any command agy runs can ask /usr/bin/security for any "
    "keychain item whose access list admits that tool."
)


def _agy_sign_in_hint() -> str | None:
    """Why a failed agy sign-in will not pass on a retry, when the sandbox is the cause: the host
    has the sandbox and the global settings leave the keychain service out of agy's policy."""
    from lionhub.agent.child_sandbox import agy_keychain_allowed
    from lionhub.tools._seatbelt import seatbelt_available

    if not seatbelt_available():
        return None
    try:
        if agy_keychain_allowed():
            return None
    except ConfigurationError:
        # The launch resolved the same settings, so they changed during the run; say nothing
        # rather than guess which policy the run had.
        return None
    return _AGY_KEYCHAIN_SIGN_IN


def _confined_agy_command(binary: str, request: GeminiCodeRequest) -> list[str]:
    """The agy argv for ``request``, run under the macOS sandbox where the host has one.

    agy's own ``--sandbox`` restricts its terminal but not where a command writes, so lionagi
    confines the whole process the way it confines the API-route tools: writes only under the
    working directory, the temporary directory and ``_AGY_STATE_DIRS``; network on, since the CLI
    talks to its service; pseudo-terminals allowed for its shell tool. The shared uv cache is not
    writable; the CLI and its commands get a new, empty one through ``UV_CACHE_DIR``, so a
    workspace's environment is synced before the CLI starts. The locations a CLI child may not
    read, the settings' ``child_sandbox.deny_read`` entries included, are unreadable to it too,
    except ``_AGY_SIGN_IN_READS``, and except ``_AGY_KEYCHAIN_DIR`` and what lies in it when the
    global settings set ``child_sandbox.agy_keychain``.
    The agent profile's ``deny_read`` entries are unreadable to it as well. The keychain service
    stays out of reach, and the login keychain folder as unreadable as the settings make it, unless
    the global settings set ``child_sandbox.agy_keychain`` (``agy_keychain_allowed``), since agy
    reads its sign-in from the login keychain.
    On a host without the sandbox a ``yolo`` request is refused, and so is one carrying the
    profile's ``deny_read`` entries, since nothing would hold them. Any other request is refused
    there too while the child sandbox is enabled, since agy's headless print mode creates new
    files and reads outside the working directory without asking; with
    ``child_sandbox: {enabled: false}`` in the global settings it runs with agy's own flags.
    """
    from lionhub.agent.child_sandbox import (
        _GEMINI_NO_SEATBELT,
        _path_list,
        agy_keychain_allowed,
        configured_deny_read,
        resolve_child_sandbox,
    )
    from lionhub.tools._seatbelt import SeatbeltPolicy, _within, seatbelt_available

    profile_reads = _path_list("profile deny_read", list(request.profile_deny_read))
    if not seatbelt_available():
        if profile_reads:
            raise ConfigurationError(
                f"the agent profile declares deny_read, which this run cannot hold: "
                f"{_GEMINI_NO_SEATBELT}; remove deny_read from the profile"
            )
        if request.yolo:
            raise ConfigurationError(
                "gemini-cli with yolo needs the macOS sandbox (/usr/bin/sandbox-exec) to keep its "
                "commands inside the working directory, and this host has none; it is refused even "
                "with the child sandbox switched off"
            )
        # The global setting only: a profile cannot switch the child sandbox off, and yolo,
        # refused above, never reaches this line.
        if resolve_child_sandbox(None).enabled:
            raise ConfigurationError(
                "gemini-cli needs the macOS sandbox (/usr/bin/sandbox-exec), and this host has "
                "none. agy's headless print mode starts in its Auto mode, which by agy's own "
                "account creates new files and reads outside the working directory without "
                "asking, so nothing here would hold a run to it. To run gemini-cli children "
                "without the sandbox, set `child_sandbox: {enabled: false}` in "
                "~/.lionagi/settings.yaml."
            )
        return [binary, *request.as_cmd_args()]
    state = []
    for directory in _AGY_STATE_DIRS:
        path = Path(os.path.expanduser(directory))
        path.mkdir(parents=True, exist_ok=True)
        state.append(path)
    keychain = agy_keychain_allowed()
    keychain_dir = Path(os.path.expanduser(_AGY_KEYCHAIN_DIR))
    deny_read = [
        p
        for p in configured_deny_read()
        if p not in _AGY_SIGN_IN_READS
        and not (keychain and _within(Path(os.path.expanduser(p)), keychain_dir))
    ]
    deny_read += [p for p in profile_reads if p not in deny_read]
    if "=" in binary:
        # /usr/bin/env would read the path as one more variable to set.
        raise ConfigurationError(f"the agy path {binary!r} contains '='; install it elsewhere")
    policy = SeatbeltPolicy.for_workspace(
        request.cwd(),
        network=True,
        extra_roots=state,
        pty=True,
        deny_read=deny_read,
        per_leg_uv_cache=True,
        keychain=keychain,
    )
    env = [f"{name}={value}" for name, value in policy.child_env]
    return policy.wrap(["/usr/bin/env", *env, binary, *request._cmd_args(native_sandbox=False)])


log = logging.getLogger("antigravity-cli")

__all__ = (
    "GeminiChunk",
    "GeminiCodeRequest",
    "GeminiSession",
    "derive_print_timeout",
    "stream_gemini_cli",
    "stream_gemini_cli_events",
    "GeminiCLIEndpoint",
    "resolve_agy_model",
)


# --------------------------------------------------------------------------- model mapping

# `agy --model` wants an exact display name + effort suffix; unknown values pass
# through so agy surfaces a clear error rather than us silently forcing a default.
_AGY_MODELS: frozenset[str] = frozenset(
    {
        "Gemini 4 Argon (Medium)",
        "Gemini 4 Argon (High)",
        "Gemini 4 Argon (Low)",
        "Gemini 4 Neon (XHigh)",
        "Gemini 4 Neon (High)",
        "Gemini 4 Neon (Medium)",
        "Gemini 4 Neon (Low)",
        "Gemini 4 Carbon (High)",
        "Gemini 4 Carbon (Medium)",
        "Gemini 4 Carbon (Low)",
        "Gemini 4 Hydrogen (XHigh)",
        "Gemini 4 Hydrogen (High)",
        "Gemini 4 Hydrogen (Medium)",
        "Gemini 4 Hydrogen (Low)",
        "Gemini 3.8 Flash (Medium)",
        "Gemini 3.8 Flash (High)",
        "Gemini 3.8 Flash (Low)",
        "Gemini 3.6 Flash (Medium)",
        "Gemini 3.6 Flash (High)",
        "Gemini 3.6 Flash (Low)",
        "Gemini 3.5 Flash (Medium)",
        "Gemini 3.5 Flash (High)",
        "Gemini 3.5 Flash (Low)",
        "Gemini 3.1 Pro (Low)",
        "Gemini 3.1 Pro (High)",
        "Claude Sonnet 4.6 (Thinking)",
        "Claude Opus 4.6 (Thinking)",
        "GPT-OSS 120B (Medium)",
    }
)

# The Gemini 4 families `agy models` lists, by the word that names each, and whether the
# family has an XHigh tier above High. A name for any other Gemini 4 family is passed
# through to agy rather than resolved to one of these.
_GEMINI_4_FAMILIES: dict[str, bool] = {
    "argon": False,
    "neon": True,
    "carbon": False,
    "hydrogen": True,
}
# Display-name prefixes that take an effort tier: (prefix, is_pro, has_xhigh).
_TIERED_FAMILIES: tuple[tuple[str, bool, bool], ...] = (
    *((f"Gemini 4 {word.title()}", False, xhigh) for word, xhigh in _GEMINI_4_FAMILIES.items()),
    ("Gemini 3.8 Flash", False, False),
    ("Gemini 3.6 Flash", False, False),
    ("Gemini 3.5 Flash", False, False),
    ("Gemini 3.1 Pro", True, False),
)
_XHIGH_FAMILIES: frozenset[str] = frozenset(
    prefix for prefix, _, xhigh in _TIERED_FAMILIES if xhigh
)


def _gemini_4_aliases(word: str, has_xhigh: bool) -> dict[str, str]:
    """``gemini-4-<word>`` and ``<word>``, bare (High) and with each tier the family has."""
    family = f"Gemini 4 {word.title()}"
    tiers = ("low", "medium", "high", "xhigh") if has_xhigh else ("low", "medium", "high")
    aliases: dict[str, str] = {}
    for stem in (f"gemini-4-{word}", word):
        aliases[stem] = f"{family} (High)"
        for tier in tiers:
            aliases[f"{stem}-{tier}"] = f"{family} ({'XHigh' if tier == 'xhigh' else tier.title()})"
    return aliases


_MODEL_ALIASES: dict[str, str] = {
    # Neon, Carbon and Hydrogen: a bare id resolves to the High tier, like Argon below;
    # suffixed forms map to their exact tier.
    **_gemini_4_aliases("neon", _GEMINI_4_FAMILIES["neon"]),
    **_gemini_4_aliases("carbon", _GEMINI_4_FAMILIES["carbon"]),
    **_gemini_4_aliases("hydrogen", _GEMINI_4_FAMILIES["hydrogen"]),
    # 4 Argon: a bare id resolves to the strong tier; suffixed forms map to their
    # exact tier.
    "gemini-4-argon": "Gemini 4 Argon (High)",
    "gemini-4-argon-high": "Gemini 4 Argon (High)",
    "gemini-4-argon-medium": "Gemini 4 Argon (Medium)",
    "gemini-4-argon-low": "Gemini 4 Argon (Low)",
    "gemini-4": "Gemini 4 Argon (High)",
    "argon": "Gemini 4 Argon (High)",
    "argon-high": "Gemini 4 Argon (High)",
    "argon-medium": "Gemini 4 Argon (Medium)",
    "argon-low": "Gemini 4 Argon (Low)",
    # Current default flash family. Google documents Low, Medium, and High
    # thinking levels; the bare id resolves to Medium.
    "gemini-3.8-flash": "Gemini 3.8 Flash (Medium)",
    "gemini-3.8-flash-high": "Gemini 3.8 Flash (High)",
    "gemini-3.8-flash-medium": "Gemini 3.8 Flash (Medium)",
    "gemini-3.8-flash-low": "Gemini 3.8 Flash (Low)",
    # Legacy 3.6 spelling stays mapped for saved specs. Gemini carries effort
    # as the model-id suffix (no separate --effort), so a bare id resolves to
    # the strong tier by default. Suffixed forms map to their exact tier.
    "gemini-3.6-flash": "Gemini 3.6 Flash (High)",
    "gemini-3.6-flash-high": "Gemini 3.6 Flash (High)",
    "gemini-3.6-flash-medium": "Gemini 3.6 Flash (Medium)",
    "gemini-3.6-flash-low": "Gemini 3.6 Flash (Low)",
    "gemini-3.6": "Gemini 3.6 Flash (High)",
    # flash family -> default medium effort
    "gemini-3-flash-preview": "Gemini 3.5 Flash (Medium)",
    "gemini-3-flash": "Gemini 3.5 Flash (Medium)",
    "gemini-3.5-flash": "Gemini 3.5 Flash (Medium)",
    "gemini-2.5-flash": "Gemini 3.5 Flash (Medium)",
    "gemini-1.5-flash": "Gemini 3.5 Flash (Medium)",
    "gemini-flash": "Gemini 3.8 Flash (Medium)",
    "flash": "Gemini 3.8 Flash (Medium)",
    # pro family -> strong (High): pro is chosen when the caller wants depth
    "gemini-3-pro-preview": "Gemini 3.1 Pro (High)",
    "gemini-3-pro": "Gemini 3.1 Pro (High)",
    "gemini-3.1-pro": "Gemini 3.1 Pro (High)",
    "gemini-2.5-pro": "Gemini 3.1 Pro (High)",
    "gemini-1.5-pro": "Gemini 3.1 Pro (High)",
    "gemini-pro": "Gemini 3.1 Pro (High)",
    "pro": "Gemini 3.1 Pro (High)",
    # cross-family models agy can also route to
    "claude-opus": "Claude Opus 4.6 (Thinking)",
    "opus": "Claude Opus 4.6 (Thinking)",
    "claude-sonnet": "Claude Sonnet 4.6 (Thinking)",
    "sonnet": "Claude Sonnet 4.6 (Thinking)",
    "gpt-oss": "GPT-OSS 120B (Medium)",
    "gpt-oss-120b": "GPT-OSS 120B (Medium)",
}


# A letter in any script, or a numeral that is not a decimal digit ("\u00b2", "\u00bd", "\u216b"):
# a word character that is neither a decimal digit nor an underscore. A combining mark
# ("\u0301") is neither: it is not a word character, so it ends a word like a separator.
_LETTER = r"[^\W\d_]"
# A number starts here unless a digit, or a digit and a dot, comes right before it:
# then it is part of a longer number ("13.6", "2.3.6", "2026.3.8"). A dot after
# anything else separates ("gemini-4-flash.3.5" names 3.5).
_NUMBER_START = r"(?<!\d)(?<!\d\.)"
# A delimited 3.6 version token, not a bare substring: matches the "3.6" in
# "gemini-3.6-flash" but not the "3.6" inside "gemini-13.6-flash", "gemini-3.60-flash"
# or "gemini-2.3.6-flash", which are different numbers.
_GEMINI_36_TOKEN = re.compile(_NUMBER_START + r"3\.6(?!\d)")
_GEMINI_38_TOKEN = re.compile(_NUMBER_START + r"3\.8(?!\d)")
# A major version 4 that is not part of a longer number and is not followed by a
# letter or numeral of any script ("gemini-4-argon", "gemini-4-flash", "gemini-v4-flash";
# not "gemini4\u00b2"). A 4 followed by a dot and a letter or numeral of any script, a
# decimal digit included ("gemini-4.0-flash", "gemini-4.5-flash", "gemini-4.x-flash",
# "gemini-4.\u00b2"), names a release this table does not list, while a trailing dot ("gemini-4.") ends
# it as it ends a dotted version. The 4 in "gemini-14-flash" or "gemini-40-flash" is a
# different number, and the 4 in "gemini-4k-flash" is a size: neither is the 4 family.
_GEMINI_4_TOKEN = re.compile(_NUMBER_START + r"4(?!\d|" + _LETTER + r"|\.[^\W_])")
# A dotted version with a one- or two-digit major and one or more dotted parts ("3.5",
# "2.5", "4.5", "3.5.1"). A four-digit major ("2026.10") is a date and a three-digit
# one ("100.5") is not a model version. A trailing dot ("3.5.") ends the version.
_DOTTED_VERSION = re.compile(_NUMBER_START + r"\d{1,2}(?:\.\d+)+(?!\d|\.\d)")
# A tier word in a free-form name stands alone: a letter of any script, or a numeral
# that is not a decimal digit, next to it makes it part of a longer word
# ("argon-highlights", "argon-allow", "argon-lowé"), which carries no tier.
_TIER_LOW = re.compile(f"(?<!{_LETTER})low(?!{_LETTER})")
_TIER_HIGH = re.compile(f"(?<!{_LETTER})(?:x?high|max)(?!{_LETTER})")
_TIER_XHIGH = re.compile(f"(?<!{_LETTER})(?:xhigh|max)(?!{_LETTER})")
_WORD = re.compile(f"{_LETTER}+")
# Words a Gemini 4 name may carry besides its family: none of them names a family.
_GEMINI_4_QUALIFIERS: frozenset[str] = frozenset(
    {"gemini", "google", "v", "preview", "latest", "exp", "experimental"}
    | {"low", "medium", "high", "xhigh", "max"}
)


def _gemini_4_families_named(key: str) -> list[str]:
    """The Gemini 4 family words in a lowercased key. ``argon`` counts wherever it appears,
    as it did before the other families existed; ``neon``, ``carbon`` and ``hydrogen`` count
    only as whole words, so a longer word that contains one (``neonate``, ``carbonite``)
    names no family."""
    words = set(_WORD.findall(key))
    return [
        family
        for family in _GEMINI_4_FAMILIES
        if (family in key if family == "argon" else family in words)
    ]


def _names_gemini_4_family(key: str) -> bool:
    return bool(_gemini_4_families_named(key))


def _with_tier(name: str, effort: str) -> str | None:
    """``name``'s family with the tier ``effort`` selects, or None when it has no tiers."""
    for prefix, is_pro, has_xhigh in _TIERED_FAMILIES:
        if name.startswith(prefix):
            return f"{prefix} ({_clamp_gemini_effort(effort, is_pro, has_xhigh=has_xhigh)})"
    return None


def _gemini_flash_family(key: str) -> str | None:
    """The Gemini family display prefix for a free-form, lowercased model key, or None
    for a Gemini 4 name this table cannot place.

    A name that spells out a dotted version keeps it, whatever else it says: 3.8 and
    3.6 pick that Flash family, and any other (2.5, 3.1, 3.5, 3.5.1, 4.5) falls back to
    3.5 Flash. A name with no dotted version that contains exactly one Gemini 4 family
    word (``argon`` anywhere in it; ``neon``, ``carbon``, ``hydrogen`` as whole words,
    see ``_gemini_4_families_named``) is that family. A name that
    contains two of them is None. Otherwise a major version 4 that is not part of a
    longer number and is followed by neither a letter nor a numeral of any script, nor
    by a dot and one of those, makes it a Gemini 4 name: 4 Argon when every other word
    in it is a qualifier (``gemini``, ``preview``, a tier), and None when another word
    could name a family this table does not list (``gemini-4-flash``,
    ``gemini-4-xenon``). Any other name is 3.5 Flash. A version inside a longer number
    or dotted string (13.6, 3.60, 2.3.6) is never a family match; a dot after anything
    but a digit separates, so ``gemini-4-flash.3.5`` names 3.5. ``resolve_agy_model``
    checks for Pro before this, so a Pro name is 3.1 Pro whatever else it says.
    """
    if _GEMINI_38_TOKEN.search(key):
        return "Gemini 3.8 Flash"
    if _GEMINI_36_TOKEN.search(key):
        return "Gemini 3.6 Flash"
    if _DOTTED_VERSION.search(key):
        return "Gemini 3.5 Flash"
    named = _gemini_4_families_named(key)
    if len(named) == 1:
        return f"Gemini 4 {named[0].title()}"
    if named:
        return None
    if _GEMINI_4_TOKEN.search(key):
        if set(_WORD.findall(key)) - _GEMINI_4_QUALIFIERS:
            return None
        return "Gemini 4 Argon"
    return "Gemini 3.5 Flash"


def resolve_agy_model(
    model: str | None,
    effort: str | None = None,
    *,
    reapply_effort: bool = False,
) -> str:
    """Map a lionagi model spec + effort onto an exact `agy --model` display name (effort folds into
    the Low/Medium/High suffix; see docs/internals/runtime.md for the precedence rules)."""
    # Matched as a lowercase word. A blank effort, or one that is not a string, is no
    # effort, so the model's default tier applies.
    effort = (effort.strip().lower() or None) if isinstance(effort, str) else None
    if not model:
        model = "gemini-4-argon"
    if model in _AGY_MODELS:
        if reapply_effort and effort is not None:
            return _with_tier(model, effort) or model
        return model
    key = model.strip().lower()
    if key in _MODEL_ALIASES:
        target = _MODEL_ALIASES[key]
        if effort is None:
            return target
        # A cross-family alias (Claude/GPT-OSS via agy) has no effort tiers.
        return _with_tier(target, effort) or target

    # Effort given but string isn't a known alias: still resolve a gemini family
    # from it so --effort works on forward-compatible model names. A Gemini 4 name
    # whose family is not listed goes to agy as given.
    is_pro = "pro" in key
    gemini_like = "flash" in key or "gemini" in key or _names_gemini_4_family(key)
    if effort is not None and (is_pro or gemini_like):
        family = "Gemini 3.1 Pro" if is_pro else _gemini_flash_family(key)
        if family is None:
            return model
        return _with_tier(family, effort) or model

    # Heuristic fallback: derive (family, effort) from a free-form string so
    # e.g. "gemini-3-pro-low" or "flash high" still resolve. The tier is a word in
    # the name: `low`, else `high`, `xhigh` or `max`, else Medium (Low for Pro);
    # `xhigh` and `max` are XHigh on a family that has it.
    if _TIER_LOW.search(key):
        heuristic = "Low"
    elif _TIER_HIGH.search(key):
        heuristic = "High"
    else:
        heuristic = "Low" if is_pro else "Medium"
    if is_pro:
        return f"Gemini 3.1 Pro ({'High' if heuristic == 'Medium' else heuristic})"
    if gemini_like:
        family = _gemini_flash_family(key)
        if family is None:
            return model
        if heuristic == "High" and family in _XHIGH_FAMILIES and _TIER_XHIGH.search(key):
            heuristic = "XHigh"
        return f"{family} ({heuristic})"

    # Not recognizable — pass through; agy rejects an invalid name clearly.
    return model


# --------------------------------------------------------------------------- request model


# A Go duration is an int64 count of nanoseconds, so nothing longer than this
# parses. It is about 292 years, which is the longest "effectively no cap" that
# can still be expressed.
_MAX_GO_DURATION_SECONDS = (2**63 - 1) // 10**9
_MAX_GO_DURATION_NANOSECONDS = 2**63 - 1
_MIN_USEFUL_PRINT_TIMEOUT_NANOSECONDS = 10**9
# The digit classes are spelled `[0-9]` rather than `\d` on purpose. Go's
# duration grammar is ASCII decimal digits only, while Python's `\d` matches
# every Unicode decimal digit, so `\d` would accept an Arabic-Indic or
# fullwidth spelling here and hand it to a parser that rejects it.
_GO_DURATION_PART = re.compile(
    r"(?P<number>(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))"
    r"(?P<unit>ns|us|µs|μs|ms|s|m|h)"
)
_GO_DURATION_UNIT_NANOSECONDS = {
    "ns": 1,
    "us": 1_000,
    "µs": 1_000,
    "μs": 1_000,
    "ms": 1_000_000,
    "s": 1_000_000_000,
    "m": 60_000_000_000,
    "h": 3_600_000_000_000,
}


def _validate_print_timeout(value: str) -> str:
    """Reject a print cap that Go cannot parse or that expires too quickly."""
    if not isinstance(value, str) or not value:
        raise ValueError("print_timeout must be a Go duration of at least 1s")

    unsigned = value
    sign = 1
    if unsigned[0] in "+-":
        sign = -1 if unsigned[0] == "-" else 1
        unsigned = unsigned[1:]

    position = 0
    nanoseconds = Decimal(0)
    try:
        while position < len(unsigned):
            part = _GO_DURATION_PART.match(unsigned, position)
            if part is None:
                raise ValueError
            part_nanoseconds = Decimal(part["number"]) * _GO_DURATION_UNIT_NANOSECONDS[part["unit"]]
            # Go's time.ParseDuration truncates each component to whole
            # nanoseconds before summing, so a sub-nanosecond fraction (e.g.
            # the ".1" in "9223372036854775807.1ns") never survives to the
            # bound check below.
            nanoseconds += part_nanoseconds.to_integral_value(rounding=ROUND_DOWN)
            position = part.end()
    except (InvalidOperation, ValueError):
        raise ValueError("print_timeout must be a parseable Go duration of at least 1s") from None

    nanoseconds *= sign
    if (
        position == 0
        or nanoseconds < _MIN_USEFUL_PRINT_TIMEOUT_NANOSECONDS
        or nanoseconds > _MAX_GO_DURATION_NANOSECONDS
    ):
        raise ValueError(
            "print_timeout must be a parseable Go duration between 1s and 9223372036854775807ns"
        )
    return value


def format_print_timeout(seconds: int | float) -> str:
    """Format a seconds value as a Go duration `agy` will parse.

    Clamps rather than raising: scientific notation, an unbounded value, or a
    non-finite one would all produce a cap agy can't parse and fails on with
    its own uninformative timeout error.
    """
    if math.isnan(seconds) or seconds == math.inf or seconds >= _MAX_GO_DURATION_SECONDS:
        return f"{_MAX_GO_DURATION_SECONDS}s"
    if seconds == -math.inf:
        return "1s"
    return f"{max(1, math.ceil(seconds))}s"


def derive_print_timeout(timeout: int | float) -> str:
    """Return an agy Go-duration cap that stays behind lionagi's deadline."""
    if timeout >= _MAX_GO_DURATION_SECONDS or not math.isfinite(timeout):
        raise ValueError(
            f"timeout must be less than {_MAX_GO_DURATION_SECONDS}s so agy's "
            "print timeout can remain after the caller deadline"
        )
    # One minute lets lionagi's deadline cancel and preserve its clearer error first.
    return format_print_timeout(timeout + 60)


class GeminiCodeRequest(BaseModel):
    """Configuration + prompt for an Antigravity CLI (`agy`) invocation."""

    model_config = ConfigDict(hide_input_in_errors=True)

    # -- conversational bits -------------------------------------------------
    prompt: str = Field(description="The prompt for the Antigravity CLI")
    system_prompt: str | None = Field(
        default=None,
        description="Prepended to the prompt — agy print mode has no separate system flag",
    )

    # -- repo / workspace ----------------------------------------------------
    repo: Path = Field(default_factory=Path.cwd, exclude=True)
    ws: str | None = None  # sub-directory under repo
    include_directories: list[str] = Field(default_factory=list)

    # -- runtime & safety ----------------------------------------------------
    model: str | None = Field(
        default="gemini-4-argon",
        description=(
            "Model spec; mapped onto an `agy --model` name by resolve_agy_model. "
            "Accepts gemini-4-argon, gemini-4-neon, gemini-4-carbon and gemini-4-hydrogen "
            "(default to the High tier; -low/-medium/-high suffixes, and -xhigh for neon and "
            "hydrogen), "
            "gemini-3.8-flash (defaults to the Medium tier), "
            "gemini-3.6-flash (defaults to the High tier), gemini-3.5-flash, "
            "gemini-3.1-pro, legacy Gemini CLI names (gemini-3-flash-preview, "
            "gemini-3-pro-preview), bare family names (flash/pro), or an exact agy "
            "display name."
        ),
    )
    yolo: bool = Field(
        default=False,
        description="Auto-approve all tool permission requests (--dangerously-skip-permissions)",
    )
    sandbox: bool = Field(
        default=False,
        description="Run agy with terminal restrictions enabled (--sandbox)",
    )
    print_timeout: str | None = Field(
        default=None,
        description="Go-duration cap for print-mode wait, e.g. '10m' (--print-timeout; agy default 5m)",
    )

    # -- conversation resume -------------------------------------------------
    resume: str | None = Field(
        default=None,
        description="Resume a previous agy conversation by id (--conversation)",
    )
    continue_recent: bool = Field(
        default=False,
        description="Continue the most recent agy conversation (--continue)",
    )

    # -- internal use --------------------------------------------------------
    verbose_output: bool = Field(default=False)
    cli_display_theme: Literal["light", "dark"] = Field(default="light")
    cli_include_summary: bool = Field(default=False)
    workload: SubagentWorkload = Field(
        default=DEFAULT_WORKLOAD,
        exclude=True,
        description=(
            "'light' runs agy confined (under lionagi's macOS sandbox where the host has one, "
            "otherwise with agy's own --sandbox) and counts against the total and gemini agent "
            "caps; 'heavy' (the default) also counts against the heavy cap."
        ),
    )
    profile_deny_read: list[str] = Field(
        default_factory=list,
        exclude=True,
        description=(
            "The agent profile's deny_read entries, added to what the macOS sandbox makes "
            "unreadable. On a host without that sandbox a request that names any is refused."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _validate_message_prompt(cls, data):
        if data.get("prompt"):
            return data
        if (data.get("resume") or data.get("continue_recent")) and data.get("messages"):
            data = dict(data)
            content = data["messages"][-1]["content"]
            data["prompt"] = ln.json_dumps(content) if isinstance(content, dict | list) else content
            return data
        return validate_message_prompt(data)

    @field_validator("include_directories", mode="after")
    @classmethod
    def _validate_include_directories(cls, v):
        return check_paths_safe(v, "include_directories")

    @model_validator(mode="after")
    def _contain_directories_in_repo(self):
        if self.include_directories:
            contain_paths_in_root(
                self.include_directories,
                _resolve_cli_path(self.repo, "working directory"),
                "include_directories",
            )
        return self

    def cwd(self) -> Path:
        return resolve_cli_workspace(self.repo, self.ws)

    def full_prompt(self) -> str:
        if self.system_prompt:
            return f"{self.system_prompt}\n\n{self.prompt}"
        return self.prompt

    def as_cmd_args(self) -> list[str]:
        """Build the argv for a headless `agy` print-mode invocation."""
        return self._cmd_args(native_sandbox=True)

    def _cmd_args(self, *, native_sandbox: bool) -> list[str]:
        """The argv; ``native_sandbox`` False leaves out agy's ``--sandbox``.

        The spawn path runs agy under lionagi's own sandbox where the host has one, and macOS
        refuses a second sandbox inside the first (``sandbox_apply: Operation not permitted``),
        so the flag is left out there; lionagi's sandbox is the confinement.
        """
        args: list[str] = [
            "-p",
            self.full_prompt(),
            "--output-format",
            "json",
            "--model",
            resolve_agy_model(self.model),
        ]
        for directory in self.include_directories:
            args += ["--add-dir", str(directory)]
        if native_sandbox and (self.sandbox or self.workload == "light"):
            args.append("--sandbox")
        if self.yolo:
            args.append("--dangerously-skip-permissions")
        if self.resume:
            args += ["--conversation", self.resume]
        elif self.continue_recent:
            args.append("--continue")
        if self.print_timeout:
            args += ["--print-timeout", _validate_print_timeout(self.print_timeout)]
        return args


# Public type aliases (preserve the historical import surface).
GeminiSession = CLISession
GeminiChunk = StreamChunk


# --------------------------------------------------------------------------- subprocess seam


async def _ndjson_from_cli(request: GeminiCodeRequest):
    if AGY_CLI is None:
        raise RuntimeError(
            "Antigravity CLI 'agy' not found. Install it and sign in "
            "(it installs to ~/.local/bin/agy); run `agy` once to authenticate."
        )
    workspace = request.cwd()
    cmd = _confined_agy_command(AGY_CLI, request)
    # agy resolves relative --add-dir entries against process cwd (no '-C' flag).
    # Default stdin DEVNULL — print mode reads nothing from stdin.
    async with contextlib.aclosing(
        ndjson_from_cli(
            cmd,
            cwd=workspace,
            engine="gemini",
            workload=request.workload,
            auth_env=GEMINI_AUTH_ENV,
        )
    ) as stream:
        async for obj in stream:
            yield obj


async def stream_gemini_cli_events(request: GeminiCodeRequest):
    """Stream the raw agy result object(s) from the CLI."""
    if not AGY_CLI:
        raise RuntimeError("Antigravity CLI 'agy' not found (expected at ~/.local/bin/agy).")
    async with contextlib.aclosing(_ndjson_from_cli(request)) as stream:
        async for obj in stream:
            yield obj


# --------------------------------------------------------------------------- pretty-print


def _pp_text(text: str, theme: str = "light") -> None:
    print_readable(f"\n> ✦ Gemini:\n{text}", theme=theme)


def _pp_final(sess: CLISession, theme: str = "light") -> None:
    usage = sess.usage or {}
    txt = (
        f"\n### Antigravity session complete\n"
        f"- conversation: {sess.session_id or 'N/A'}\n"
        f"- turns: {sess.num_turns}\n"
        f"- duration: {sess.duration_ms} ms\n"
        f"- tokens: {usage.get('input_tokens', 0)}/{usage.get('output_tokens', 0)} "
        f"(thinking {usage.get('thinking_tokens', 0)})"
    )
    print_readable(txt, theme=theme)


# --------------------------------------------------------------------------- main parser


async def stream_gemini_cli(
    request: GeminiCodeRequest,
    session: CLISession | None = None,
    *,
    on_text: Callable[[str], None] | None = None,
    on_tool_use: Callable[[dict[str, Any]], None] | None = None,
    on_tool_result: Callable[[dict[str, Any]], None] | None = None,
    on_final: Callable[[CLISession], None] | None = None,
) -> AsyncIterator[StreamChunk | CLISession]:
    """Run agy in json print mode and project its result into StreamChunks; on_tool_use/on_tool_result
    are accepted for interface parity but never fire (agy's json format has no per-tool stdout events)."""
    if session is None:
        session = CLISession()
    theme = request.cli_display_theme or "light"
    _start = current_time()

    saw_object = False
    teardown_error_emitted = False
    async with contextlib.aclosing(stream_gemini_cli_events(request)) as stream:
        while True:
            try:
                obj = await anext(stream)
            except StopAsyncIteration:
                break
            except RuntimeError as exc:
                if isinstance(exc, ProviderTeardownError) or (
                    "event loop is closed" in str(exc).casefold()
                ):
                    session.is_error = True
                    # Failed like a failed turn, so the invoke result names no
                    # model, as the stream does once this error chunk voids it.
                    session.model = None
                    error = ProviderTeardownError("agy teardown failed: Event loop is closed")
                    sc = StreamChunk(type="error", content=str(error), is_error=True)
                    session.chunks.append(sc)
                    teardown_error_emitted = True
                    yield sc
                    break
                raise
            else:
                if not isinstance(obj, dict):
                    continue
                saw_object = True
                status = str(obj.get("status", "")).upper()
                response = (obj.get("response") or "").strip()
                cli_error = str(obj.get("error") or "").strip()

                session.session_id = obj.get("conversation_id") or session.session_id
                session.result = response
                session.usage = obj.get("usage", {}) or {}
                session.num_turns = obj.get("num_turns")
                duration = obj.get("duration_seconds")
                if duration is not None:
                    session.duration_ms = int(float(duration) * 1000)
                session.is_error = status not in ("SUCCESS", "")

                # A success with no content is treated as an error rather than
                # accepted, so a turn that produced nothing never reads as a complete
                # answer. A denied tool call is one cause, but headless print mode
                # creates new files without asking (measured on agy 1.5.19), so nothing
                # here bounds a run's writes: the Seatbelt policy `_confined_agy_command`
                # builds is what keeps them inside the working directory and the state
                # roots.
                empty_success = not session.is_error and not response
                if empty_success:
                    session.is_error = True

                # Only a model agy itself reports for a turn that succeeded is
                # recorded, so the requested model never reads as the served one. A
                # failed turn clears it, including a model an earlier turn reported;
                # an object that succeeds and names no model keeps the last one.
                reported = obj.get("model")
                name = reported.strip() if isinstance(reported, str) else ""
                if session.is_error:
                    session.model = None
                elif name:
                    session.model = name

                # Captured before the error branch: a failed turn can still report
                # a live conversation id to resume into. Emitted for a reported
                # model too, so the stream and the invoke result name the same one.
                if session.session_id or session.model:
                    sys_sc = StreamChunk(
                        type="system",
                        metadata={"session_id": session.session_id, "model": session.model},
                    )
                    session.chunks.append(sys_sc)
                    yield sys_sc

                if session.is_error:
                    if empty_success:
                        msg = (
                            "agy reported status=SUCCESS with no response content, and "
                            "named no cause. A refused new file is not it: headless print "
                            "mode creates new files without asking. A tool call auto-denied for "
                            "want of a permission prompt is a cause this cannot rule out; "
                            "re-run with yolo to auto-approve tools, or add an allow-rule "
                            "under permissions.allow in the agy settings."
                        )
                        if cli_error:
                            msg = f"{msg} CLI error: {cli_error}"
                        session.result = msg
                    else:
                        # Leads with status, not delivered content, so a degraded
                        # termination doesn't impersonate a complete response.
                        detail = cli_error or response[:500]
                        msg = f"agy returned status={status or 'UNKNOWN'}"
                        if detail:
                            msg = f"{msg}: {detail}"
                        if _AGY_SIGN_IN_FAILED.search(detail) and (hint := _agy_sign_in_hint()):
                            msg = f"{msg}. {hint}"
                    sc = StreamChunk(type="error", content=msg, is_error=True, metadata=obj)
                    session.chunks.append(sc)
                    yield sc
                else:
                    if on_text and response:
                        await maybe_await(on_text(response))
                    if request.verbose_output and response:
                        _pp_text(response, theme)
                    sc = StreamChunk(type="text", content=response, metadata=obj)
                    session.chunks.append(sc)
                    yield sc

                    # Terminal usage/turns/duration — the only channel run.py reads
                    # provider-reported usage from (persisted onto model_response).
                    result_meta: dict[str, Any] = {
                        # The run record keeps the requested model when agy reports
                        # none; result chunks are never read as the served model.
                        "model": session.model or resolve_agy_model(request.model),
                        "conversation_id": session.session_id,
                        "status": status or "SUCCESS",
                    }
                    if session.usage:
                        result_meta["usage"] = session.usage
                    if session.num_turns is not None:
                        result_meta["num_turns"] = session.num_turns
                    if session.duration_ms is not None:
                        result_meta["duration_ms"] = session.duration_ms
                    result_sc = StreamChunk(type="result", metadata=result_meta)
                    session.chunks.append(result_sc)
                    yield result_sc

    if not teardown_error_emitted and not saw_object and not session.result:
        # rc==0 but nothing parseable (e.g. agy printed a plain-text error line).
        session.is_error = True
        session.result = "agy produced no parseable json response"
        sc = StreamChunk(type="error", content=session.result, is_error=True)
        session.chunks.append(sc)
        yield sc

    if session.num_turns is None:
        session.num_turns = 1
    if session.duration_ms is None:
        session.duration_ms = int((current_time() - _start) * 1000)

    if on_final:
        await maybe_await(on_final(session))
    if request.verbose_output:
        _pp_final(session, theme)

    yield session


# --------------------------------------------------------------------------- endpoint

_GEMINI_HANDLER_PARAMS = (
    "on_text",
    "on_tool_use",
    "on_tool_result",
    "on_final",
)


@GeminiCodeConfigs.CLI.register
class GeminiCLIEndpoint(AgenticHandlersMixin, AgenticEndpoint):
    transport_arg_keys = _GEMINI_HANDLER_PARAMS
    _handler_params = _GEMINI_HANDLER_PARAMS
    _handler_kwarg = "gemini_handlers"
    _request_model = GeminiCodeRequest
    _filter_model_fields = False
    # streams_first_output_early stays False: agy's json mode yields only after
    # the whole result arrives, so a first-chunk watchdog can't tell it from a hang.

    def __init__(self, config: EndpointConfig = None, **kwargs):
        handlers = kwargs.pop("gemini_handlers", None)
        super().__init__(config=config, **kwargs)
        self._init_handlers(handlers)

    def prepare_run_request(
        self, request_kwargs: dict[str, Any], *, stream_timeout: int | float | None
    ) -> None:
        if (
            self._request_model is not GeminiCodeRequest
            or request_kwargs.get("print_timeout") is not None
            or self.config.kwargs.get("print_timeout") is not None
        ):
            return
        if stream_timeout is not None:
            request_kwargs["print_timeout"] = derive_print_timeout(stream_timeout)
        else:
            from lionagi.config import settings

            request_kwargs["print_timeout"] = format_print_timeout(
                settings.LIONAGI_ANTIGRAVITY_PRINT_TIMEOUT
            )

    @property
    def gemini_handlers(self):
        return self._handlers

    @gemini_handlers.setter
    def gemini_handlers(self, value: dict):
        self._set_handlers(value)

    async def stream(self, request, **kwargs) -> AsyncIterator[StreamChunk]:
        handlers = self._runtime_handlers(kwargs)
        if isinstance(request, dict) and "request" in request:
            request_obj = request["request"]
        else:
            payload, _ = self.create_payload(request, **kwargs)
            request_obj = payload["request"]
        async with contextlib.aclosing(stream_gemini_cli(request_obj, **handlers)) as gen:
            async for item in gen:
                if isinstance(item, CLISession):
                    if item.is_error and not any(c.type == "error" for c in item.chunks):
                        yield StreamChunk(
                            type="error",
                            content=item.result or "Antigravity session failed",
                            is_error=True,
                        )
                    continue
                yield item

    async def _call(self, payload: dict, headers: dict, **kwargs):
        request: GeminiCodeRequest = payload["request"]
        session = CLISession()
        handlers = self._runtime_handlers(kwargs)
        responses: list[Any] = []

        async with contextlib.aclosing(stream_gemini_cli(request, session, **handlers)) as gen:
            async for chunk in gen:
                responses.append(chunk)

        log.info("Antigravity session %s finished (%d chunks)", session.session_id, len(responses))
        if session.is_error:
            # Classified on every failure agy itself reported, in order, never
            # the turn's response: each failed object's error text, or for a
            # success with no content the chunk that says so. A failed status
            # with no error text counts only when no object named its failure,
            # and a teardown failure or unparseable output only when agy
            # reported nothing. A failed turn keeps the provider session it ran
            # in, as a returned one does.
            named: list[str] = []
            statuses: list[str] = []
            unreported: list[str] = []
            for c in session.chunks:
                if c.type != "error" or not c.is_error:
                    continue
                obj = c.metadata if isinstance(c.metadata, dict) else {}
                if not obj:
                    if c.content:
                        unreported.append(c.content)
                    continue
                status = str(obj.get("status", "")).upper()
                error = str(obj.get("error") or "").strip()
                if status in ("SUCCESS", ""):
                    named.append(c.content)
                elif error:
                    # The raised error is what a run reports, so it carries the hint too.
                    if _AGY_SIGN_IN_FAILED.search(error) and (hint := _agy_sign_in_hint()):
                        error = f"{error}. {hint}"
                    named.append(error)
                else:
                    statuses.append(f"agy returned status={status}")
            said = list(dict.fromkeys(named or statuses or unreported))
            if session.session_id:
                self.session_id = session.session_id
            raise classify_provider_error(
                "\n".join(said) or "Antigravity session failed",
                status=session.error_status,
            )
        if not session.result:
            texts = [c.content for c in session.chunks if c.type == "text" and c.content]
            session.result = "\n".join(texts)
        # Unconditional: the bounded activity record carries no tool inputs,
        # so it needs no redaction and costs a few keys. The full summary,
        # which does carry inputs, stays opt-in.
        session.populate_activity()
        if request.cli_include_summary:
            session.populate_summary()

        return to_dict(session, recursive=True)
