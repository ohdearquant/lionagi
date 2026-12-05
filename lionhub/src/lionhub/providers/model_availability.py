# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Whether a CLI provider's signed-in account lists the model a run is about to use.

`li agent` asks before the provider child starts. The answer is one of three:

- ``available``: the account's own model list, read now, names the model.
- ``unavailable``: that list, read now for the account, does not name it. The run is refused.
- ``unverified``: there is no list to trust. The run goes ahead and the launch says so.

Codex: ``codex debug models`` under the run's ``CODEX_HOME``. Signed in, the CLI fetches the list
for the home's identity and rewrites ``models_cache.json`` there; with no sign-in it answers from
a list bundled with the binary, with exit 0 all the same (measured on codex-cli 0.173.0: the
bundled list held models the account's did not, and lacked one it had). So the list counts only
when the home holds ``auth.json`` and the cache's ``fetched_at`` is not older than the call;
anything else is unverified. A model the list marks hidden is still listed, so it is available.
That list is the sign-in's own, so it decides only for a run whose model goes to the sign-in's
provider (``openai``). A run that selects another model provider (``--oss``, a ``model_provider``
in its ``-c`` overrides, where a config profile named as the model also lands, in its ``-p``
profile's table, or in the home config's root) is unverified and the CLI is not asked: the
account's list says nothing about a model served on another provider's key.
The listing runs as a plain child of this process with the run's environment, outside the run's
sandbox: it writes the cache into the account's home and fetches over the network, which a
confined child may not do, and it carries no prompt.

Antigravity: ``agy models`` as the run's account under its child policy (``_probe_agy_model``),
whose ``unknown`` is unverified here.

Claude Code: the CLI has no command that lists an account's models, so always unverified.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

__all__ = ("ModelAvailability", "check_model_availability")

Availability = Literal["available", "unavailable", "unverified"]

_LISTING_TIMEOUT = 20.0
_LISTING_MAX_BYTES = 4 * 1024 * 1024
_CACHE_MAX_BYTES = 4 * 1024 * 1024
_CODEX_CACHE_FILE = "models_cache.json"
_CODEX_AUTH_FILE = "auth.json"
# The model provider a codex sign-in serves, and codex's own default.
_CODEX_ACCOUNT_PROVIDER = "openai"
# RFC 3339 with any number of fraction digits; the fraction is dropped, so the comparison is to
# the whole second.
_TIMESTAMP = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:\d{2})")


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
    ``codex_home``, ``deny_read``, ``workload``, ``yolo``, ``bypass``). *codex_request* holds the
    codex request settings that choose a model provider (``config_overrides``, ``profile``,
    ``oss``), as the run's endpoint carries them. None for a provider
    that is not a CLI with a signed-in account. A configuration refusal from the Antigravity
    probe is raised; every other failure to read a list is an unverified answer.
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

        answer = await _probe_agy_model(model, dict(profile or {}))
        if answer == "available":
            return ModelAvailability(model, "available", "the account's model list names it")
        if answer == "unavailable":
            return ModelAvailability(
                model, "unavailable", "the account's model list, read now, does not name it"
            )
        return ModelAvailability(
            model, "unverified", "the Antigravity CLI's model list could not be read"
        )
    if canonical in _CLAUDE_PROVIDER_NAMES:
        return ModelAvailability(
            model, "unverified", "the Claude Code CLI has no command that lists an account's models"
        )
    return None


async def _codex_availability(
    model: str, env: Mapping[str, str] | None, request: Mapping[str, Any] | None
) -> ModelAvailability:
    from lionhub.providers.openai import codex as codex_module
    from lionhub.providers.openai._codex_profile import codex_home_for_env

    def unverified(reason: str) -> ModelAvailability:
        return ModelAvailability(model, "unverified", reason)

    cli = codex_module.CODEX_CLI
    if not cli:
        return unverified("the codex CLI was not found")
    child_env = dict(os.environ if env is None else env)
    try:
        home = codex_home_for_env(child_env)
    except Exception as exc:  # noqa: BLE001 - the run's own launch reports a bad home
        return unverified(f"the codex home could not be resolved ({exc})")
    try:
        routed = _codex_model_provider(home, request or {})
    except ValueError as exc:
        return unverified(f"the run's model provider could not be read ({exc})")
    if routed != _CODEX_ACCOUNT_PROVIDER:
        return unverified(
            f"the run's codex config sends the model to the model provider {routed!r}, not to "
            "the account's own sign-in, so the account's model list does not cover it"
        )
    if not (home / _CODEX_AUTH_FILE).is_file():
        return unverified(
            "the codex home holds no sign-in, so the CLI would answer from the model list "
            "bundled with it"
        )
    started = datetime.now(UTC).replace(microsecond=0)
    try:
        code, output = await _run_listing([cli, "debug", "models"], child_env)
    except TimeoutError:
        return unverified(f"codex debug models did not answer within {_LISTING_TIMEOUT:.0f}s")
    except (OSError, ValueError) as exc:
        return unverified(f"codex debug models could not be run or read ({exc})")
    if code != 0:
        return unverified(f"codex debug models exited {code}")
    fetched = _cache_fetched_at(home / _CODEX_CACHE_FILE)
    if fetched is None or fetched < started:
        return unverified(
            "the CLI did not fetch the account's model list during the check (its model "
            "cache was not rewritten), so its answer may be the list bundled with it"
        )
    slugs = _listed_slugs(output)
    if slugs is None:
        return unverified("codex debug models printed no model list of the expected shape")
    if model in slugs:
        return ModelAvailability(model, "available", "the account's model list names it")
    return ModelAvailability(
        model,
        "unavailable",
        f"the account's model list, fetched now, names {len(slugs)} models and not this one",
    )


def _codex_model_provider(home: Path, request: Mapping[str, Any]) -> str:
    """The model provider a codex run sends its model to, in the order codex applies them:
    ``--oss``, a ``model_provider`` among the ``-c`` overrides, the ``-p`` profile's table in the
    home config, the home config's root key, then codex's default. ValueError when the home
    config cannot be read. The home config is read even for a run that ignores it, which can
    only turn an answer into unverified."""
    from lionhub.providers._cli_subprocess import reveal_redacted
    from lionhub.providers.openai._codex_profile import _read_codex_config

    if request.get("oss"):
        return "oss"
    overrides = reveal_redacted(request.get("config_overrides")) or {}
    for key, value in overrides.items():
        if isinstance(key, str) and key.strip().strip("\"'").strip() == "model_provider":
            return value if isinstance(value, str) else repr(value)
    config = _read_codex_config(home / "config.toml") or {}
    profile = request.get("profile")
    profiles = config.get("profiles")
    if isinstance(profile, str) and profile and isinstance(profiles, dict):
        table = profiles.get(profile)
        if isinstance(table, dict) and "model_provider" in table:
            value = table["model_provider"]
            return value if isinstance(value, str) else repr(value)
    if "model_provider" in config:
        value = config["model_provider"]
        return value if isinstance(value, str) else repr(value)
    return _CODEX_ACCOUNT_PROVIDER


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
    except ValueError:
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
    """The ``fetched_at`` of a codex model cache, to the second, or None if it cannot be read."""
    try:
        with path.open("rb") as handle:
            data = handle.read(_CACHE_MAX_BYTES + 1)
    except OSError:
        return None
    if len(data) > _CACHE_MAX_BYTES:
        return None
    try:
        cache = json.loads(data)
    except ValueError:
        return None
    stamp = cache.get("fetched_at") if isinstance(cache, dict) else None
    if not isinstance(stamp, str):
        return None
    match = _TIMESTAMP.fullmatch(stamp.strip())
    if match is None:
        return None
    whole, offset = match.groups()
    try:
        return datetime.fromisoformat(whole + ("+00:00" if offset == "Z" else offset))
    except ValueError:
        return None
