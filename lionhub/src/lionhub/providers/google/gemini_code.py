# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Antigravity CLI (`agy`) backend for the `gemini-code` / `gemini-cli` provider — see docs/internals/runtime.md."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import math
import os
import re
import tempfile
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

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
from lionagi.settings import user_settings_path
from lionagi.utils import to_dict
from lionhub.providers._agentic_handlers import AgenticHandlersMixin
from lionhub.providers._child_environment import Login, select_antigravity_login
from lionhub.providers._cli_runtime_fields import ChildEnvironment
from lionhub.providers._cli_subprocess import (
    GEMINI_AUTH_ENV,
    CLIExitError,
    _resolve_cli_path,
    discover_cli,
    message_entries,
    ndjson_from_cli,
    print_readable,
    redact_runtime_fields_in_place,
    resolve_cli_workspace,
    validate_message_prompt,
)
from lionhub.providers._subagent_admission import (
    DEFAULT_WORKLOAD,
    SubagentWorkload,
    refuse_heavy_confinement_at_light,
)

# CONTEXT_WINDOWS is defined in ._config and re-exported here.
from ._agy_models import _DEFAULT_MODEL, resolve_agy_model
from ._config import GEMINI_CODE_CONTEXT_WINDOWS as CONTEXT_WINDOWS  # noqa: F401
from ._config import GeminiCodeConfigs

if TYPE_CHECKING:
    from lionhub.providers.model_availability import ModelAvailability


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

#: What agy reports when it cannot sign in. agy keeps its sign-in in the macOS login keychain when
#: that is unlocked. The sandbox never gives agy the keychain service (ADR-0041 Amendment 19), so a
#: sign-in kept there cannot be read, and neither a retry nor the same sign-in again helps. A sign-in
#: made with the keychain out of reach is kept in a file, which the child can read.
_AGY_SIGN_IN_FAILED = re.compile(r"authentication\s+failed\s+or\s+timed\s+out", re.IGNORECASE)

#: Where the docs show a sign-in the sandboxed child can use.
_AGY_SIGN_IN_DOCS = (
    "https://ohdearquant.github.io/lionagi/cli-reference/"
    "#signing-in-to-the-antigravity-cli-on-macos"
)

#: Set for every agy child on macOS and Linux (Windows has no env(1) to set it through). agy updates itself in the background (its troubleshooting page names
#: this variable), and an update replaces the installed CLI, so one run would change which
#: version, and which way of signing in, the next run starts with.
_AGY_CHILD_ENV: tuple[str, ...] = ("AGY_CLI_DISABLE_AUTO_UPDATE=true",)

#: The names `_AGY_CHILD_ENV` sets. The sandbox's own child environment never sets one of them
#: again, so a configured value cannot turn the self-updater back on.
_AGY_FORCED: frozenset[str] = frozenset(item.split("=", 1)[0] for item in _AGY_CHILD_ENV)


def _agy_sign_in_hint() -> str | None:
    """Why a failed agy sign-in may not pass on a retry, where the sandbox can be the cause. agy is
    not run to read its version: that run would be outside the sandbox."""
    from lionhub.tools._seatbelt import seatbelt_available

    if not seatbelt_available():
        return None
    return (
        "agy keeps its sign-in in the macOS login keychain when that is unlocked, and the sandbox "
        "lionagi runs agy in never opens the keychain, so a sign-in kept there cannot be read and "
        "signing in again the same way does not change that; for a sign-in the sandbox can read, "
        f"see {_AGY_SIGN_IN_DOCS}"
    )


#: What ``no_access`` hands agy. ``write_file`` covers its ``edit_file`` and ``command`` its
#: ``run_command`` and ``run_workflow``; the rules hold in its subagents, swarm workers and timers.
#: agy 1.6.1 has no URL tool, and the MCP rule has not been seen to act (ADR-0041 Amendment 22).
#: ``toolPermission`` alone does not stop a tool that no rule can name, such as its web search.
_NO_ACCESS_SETTINGS = (
    '{"toolPermission":"strict","permissions":{"deny":["read_file(*)","write_file(*)",'
    '"command(*)","read_url(*)","execute_url(*)","mcp(*)"]}}'
)


def _confined_agy_command(binary: str, request: GeminiCodeRequest) -> list[str]:
    return _confined_agy_argv(
        binary,
        workspace=request.cwd(),
        profile_deny_read=request.profile_deny_read,
        yolo=request.yolo,
        argv=lambda native: (
            request.as_cmd_args() if native else request._cmd_args(native_sandbox=False)
        ),
        read_only=request.profile_read_only,
        include_directories=request.include_directories,
        repo=request.repo,
        output_dir=request.output_dir,
    )


def _confined_agy_argv(
    binary: str,
    *,
    workspace: Path,
    profile_deny_read: tuple[str, ...],
    yolo: bool,
    argv: Callable[[bool], list[str]],
    read_only: bool = False,
    include_directories: Sequence[str | Path] = (),
    repo: Path | None = None,
    output_dir: str | None = None,
) -> list[str]:
    """The agy argv run under the macOS sandbox where the host has one.

    agy's own ``--sandbox`` restricts its terminal but not where a command writes, so lionagi
    confines the whole process the way it confines the API-route tools: writes only under the
    working directory, the temporary directory and ``_AGY_STATE_DIRS``; network on, since the CLI
    talks to its service; pseudo-terminals allowed for its shell tool. The shared uv cache is not
    writable; the CLI and its commands get a new, empty one through ``UV_CACHE_DIR``, so a
    workspace's environment is synced before the CLI starts. The locations a CLI child may not
    read, the settings' ``child_sandbox.deny_read`` entries included, are unreadable to it too,
    except ``_AGY_SIGN_IN_READS``. The agent profile's ``deny_read`` entries are unreadable to it
    as well. The keychain service is out of reach whatever the settings say; a launch whose global
    settings still set ``child_sandbox.agy_keychain`` logs a warning that it does nothing.
    ``read_only`` (the agent profile's key, ADR-0041 Amendment 15) takes the working directory out
    of the writable roots, so the run writes only under the temporary directory and
    ``_AGY_STATE_DIRS``; the include directories are not writable roots either.
    ``output_dir``, a written graph node's output directory outside its working directory, is
    one more writable root.
    The roots are those ``_agy_read_only_roots`` returns, which refuses a nesting of the two kinds,
    and the launch is refused when the policy's writable roots differ from them.
    On a host without the sandbox a ``yolo`` request is refused, and so is one carrying the
    profile's ``deny_read`` entries or ``read_only``, since nothing would hold them. Any other
    request is refused there too while the child sandbox is enabled, since agy's headless print
    mode creates new files and reads outside the working directory without asking; with
    ``child_sandbox: {enabled: false}`` in the global settings it runs with agy's own flags.
    """
    from lionhub.agent.child_sandbox import (
        _GEMINI_NO_SEATBELT,
        _agy_keychain_set,
        _output_dir_root,
        _path_list,
        configured_deny_read,
        resolve_child_sandbox,
    )
    from lionhub.tools._seatbelt import SeatbeltPolicy, seatbelt_available

    profile_reads = _path_list("profile deny_read", list(profile_deny_read))
    if "=" in binary:
        # /usr/bin/env would read the path as one more variable to set.
        raise ConfigurationError(f"the agy path {binary!r} contains '='; install it elsewhere")
    if not seatbelt_available():
        if read_only:
            raise ConfigurationError(
                "the agent profile declares read_only, which this run cannot hold: the Antigravity "
                "CLI is kept from writing its working directory only by the macOS sandbox "
                "(/usr/bin/sandbox-exec), and this host has none; remove read_only from the profile"
            )
        if profile_reads:
            raise ConfigurationError(
                f"the agent profile declares deny_read, which this run cannot hold: "
                f"{_GEMINI_NO_SEATBELT}; remove deny_read from the profile"
            )
        if yolo:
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
                f"{user_settings_path(check=False)}."
            )
        if os.name == "nt":
            # Windows has no env(1) to set `_AGY_CHILD_ENV` through, so there the self-updater
            # stays as agy itself sets it.
            return [binary, *argv(True)]
        return ["/usr/bin/env", *_AGY_CHILD_ENV, binary, *argv(True)]
    roots = (
        _agy_read_only_roots(workspace, include_directories, repo or workspace)
        if read_only
        else None
    )
    state = []
    for directory in _AGY_STATE_DIRS:
        path = Path(os.path.expanduser(directory))
        path.mkdir(parents=True, exist_ok=True)
        state.append(path)
    if output_dir:
        state.append(Path(_output_dir_root(output_dir)))
    if _agy_keychain_set():
        log.warning(
            "child_sandbox.agy_keychain is on in %s and does nothing: the sandbox never gives "
            "gemini-cli the keychain, so a sign-in agy keeps there cannot be read. The setting can "
            "be removed.",
            user_settings_path(check=False),
        )
    deny_read = [p for p in configured_deny_read() if p not in _AGY_SIGN_IN_READS]
    deny_read += [p for p in profile_reads if p not in deny_read]
    policy = SeatbeltPolicy.for_workspace(
        workspace,
        network=True,
        extra_roots=state,
        pty=True,
        deny_read=deny_read,
        per_leg_uv_cache=True,
    )
    if roots is not None:
        policy = dataclasses.replace(
            policy,
            writable_roots=tuple(r for r in policy.writable_roots if r not in roots["read_only"]),
        )
        if set(policy.writable_roots) != set(roots["writable"]):
            raise ConfigurationError(
                f"read_only: the sandbox policy would let the run write under "
                f"{list(policy.writable_roots)}, not only under {roots['writable']}, the roots a "
                "read_only run records; the run is not started"
            )
    env = [f"{name}={value}" for name, value in policy.child_env if name not in _AGY_FORCED]
    return policy.wrap(["/usr/bin/env", *_AGY_CHILD_ENV, *env, binary, *argv(False)])


def _agy_read_only_roots(
    workspace: Path, include_directories: Sequence[str | Path], repo: Path
) -> dict[str, list[str]]:
    """The roots of a ``read_only`` run (ADR-0041 Amendment 15), resolved: ``read_only``, the
    working directory and each include directory, which the run may read and not write;
    ``writable``, the temporary directory and ``_AGY_STATE_DIRS``, created here as the launch
    creates them, the only places it may write. The CLI is handed an include directory as
    written, so a relative one is resolved against both ``repo`` and the working directory and
    each spelling is kept.

    Raises:
        ConfigurationError: a writable root is a read-only root or lies inside one, so part of
            it could be written; or a read-only root lies inside a writable root, where a command
            could move a directory above it and write the moved tree.
    """
    from lionhub.tools._seatbelt import _within

    read_only = [str(_resolve_cli_path(workspace, "working directory"))]
    for entry in include_directories:
        for base in (repo, workspace):
            resolved = str(_resolve_cli_path(base / entry, "include_directories"))
            if resolved not in read_only:
                read_only.append(resolved)
    writable = [str(Path(tempfile.gettempdir()).expanduser().resolve())]
    for directory in _AGY_STATE_DIRS:
        path = Path(os.path.expanduser(directory))
        path.mkdir(parents=True, exist_ok=True)
        resolved = str(path.resolve())
        if resolved not in writable:
            writable.append(resolved)
    for root in writable:
        for locked in read_only:
            if _within(Path(root), Path(locked)):
                raise ConfigurationError(
                    f"read_only: the writable directory {root!r} lies inside {locked!r}, which "
                    "read_only keeps from being written, so part of it could be written; start "
                    "the agent from a directory that holds neither the temporary directory nor "
                    "the Antigravity CLI's state directory"
                )
            if _within(Path(locked), Path(root)):
                raise ConfigurationError(
                    f"read_only: {locked!r}, which read_only keeps from being written, lies "
                    f"inside the writable directory {root!r}, where a command could move a "
                    "directory above it and write the moved tree; start the agent from a "
                    "directory outside it"
                )
    return {"read_only": read_only, "writable": writable}


def _agy_read_only_record(endpoint: Any, repo: str | Path | None) -> dict[str, list[str]]:
    """``_agy_read_only_roots`` for the request ``endpoint`` sends when it runs with ``repo`` as
    its working directory (the current directory when None), as a run's ``run.json`` records
    them before the run starts."""
    payload, _ = endpoint.create_payload(
        {"prompt": "read_only check", **({"repo": repo} if repo else {})}
    )
    request = payload["request"]
    return _agy_read_only_roots(request.cwd(), request.include_directories, request.repo)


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
        default=_DEFAULT_MODEL,
        description=(
            "Model spec; mapped onto an `agy --model` name by resolve_agy_model. "
            "An agy display name is used as written. A short name listed in "
            "lionhub/providers/google/models.yaml (gemini-4-neon, neon, gemini-helium, "
            "claude-opus-5-5, ...) becomes its display name, and takes a "
            "-low/-medium/-high/-xhigh suffix for each tier its family has. Any other "
            "name is sent to agy as written."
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
    no_access: bool = Field(
        default=False,
        description=(
            "Deny agy and its subagents every file and command tool, and set rules for URL and "
            "MCP tools (--settings). Its web search, subagents, swarm and timers still answer. "
            "Refused together with yolo."
        ),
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
    confinement: SubagentWorkload | None = Field(
        default=None,
        exclude=True,
        description=(
            "The sandbox class when it is set apart from the admission class: 'light' runs "
            "agy confined as that workload would, and `workload` then sets only the caps the "
            "agent counts against. None (the default) follows `workload`."
        ),
    )

    @model_validator(mode="after")
    def _refuse_heavy_confinement_at_light(self):
        refuse_heavy_confinement_at_light(self.workload, self.confinement)
        return self

    @model_validator(mode="after")
    def _refuse_no_access_with_yolo(self):
        if self.no_access and self.yolo:
            raise ValueError("no_access cannot be combined with yolo, which approves every tool")
        return self

    profile_deny_read: list[str] = Field(
        default_factory=list,
        exclude=True,
        description=(
            "The agent profile's deny_read entries, added to what the macOS sandbox makes "
            "unreadable. On a host without that sandbox a request that names any is refused."
        ),
    )
    profile_read_only: bool = Field(
        default=False,
        exclude=True,
        description=(
            "The agent profile's read_only key: the macOS sandbox takes the working directory "
            "out of the writable roots, so the run writes only under the temporary directory "
            "and the CLI's state directory. On a host without that sandbox it is refused."
        ),
    )
    output_dir: str | None = Field(
        default=None,
        exclude=True,
        description=(
            "A written graph node's output directory, outside its working directory: one more "
            "writable root of the macOS sandbox. None adds nothing."
        ),
    )

    # -- process (runtime-only, never rendered as CLI args) ------------------
    env: ChildEnvironment = None

    @model_validator(mode="before")
    @classmethod
    def _validate_message_prompt(cls, data):
        # First, before anything here can raise: this validator holds the whole
        # raw input, and pydantic quotes a failing validator's input verbatim.
        redact_runtime_fields_in_place(data)
        if not isinstance(data, Mapping):
            # Pydantic reports input that is not a mapping as a model_type error.
            return data
        if data.get("prompt"):
            return data
        if (data.get("resume") or data.get("continue_recent")) and data.get("messages"):
            data = dict(data)
            if not (entries := message_entries(data["messages"])):
                # An empty one-shot iterable is truthy until it is read.
                raise ValueError("messages or prompt required")
            content = entries[-1]["content"]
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
        if native_sandbox and (self.sandbox or (self.confinement or self.workload) == "light"):
            args.append("--sandbox")
        if self.yolo:
            args.append("--dangerously-skip-permissions")
        if self.no_access:
            args += ["--settings", _NO_ACCESS_SETTINGS]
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


_MODEL_LIST_TIMEOUT = 10.0
_MODEL_LIST_MAX_BYTES = 64 * 1024


def _listed_model_availability(output: bytes, model: str) -> str:
    """Interpret a complete, recognized models listing. Other CLI output is inconclusive."""

    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate field in model listing")
        return fields

    report = json.loads(output, object_pairs_hook=unique_fields)
    if not isinstance(report, dict) or report.get("status") != "SUCCESS" or report.get("error"):
        return "unknown"
    command = report.get("command")
    if not isinstance(command, dict) or command.get("name") != "models":
        return "unknown"
    data = command.get("data")
    if not isinstance(data, dict) or data.keys() != {"models"}:
        return "unknown"
    rows = data["models"]
    if not isinstance(rows, list) or not rows:
        return "unknown"
    names = set()
    for row in rows:
        if not isinstance(row, dict) or row.keys() - {"id", "label"}:
            return "unknown"
        model_id, label = row.get("id"), row.get("label", "")
        if not isinstance(model_id, str) or not model_id.strip() or not isinstance(label, str):
            return "unknown"
        names.add(model_id)
        if label:
            names.add(label)
    return "available" if model in names else "unavailable"


def _agy_models_args(native: bool, profile: Mapping[str, Any]) -> list[str]:
    """The arguments the model-listing check hands agy for *profile*: JSON output and the
    ``models`` command, with agy's own ``--sandbox`` where agy runs without the macOS sandbox
    (*native*) and the profile is confined ``light``, as a run of it would be."""
    confinement = profile.get("confinement") or profile.get("workload", DEFAULT_WORKLOAD)
    return [
        "--output-format=json",
        *(["--sandbox"] if native and confinement == "light" else []),
        "models",
    ]


class _ListingRefusedError(Exception):
    """A model listing the check does not read; the message says why."""


async def _probe_agy_model(model: str, profile: dict[str, Any]) -> ModelAvailability:
    """Check the selected run's model using its own CLI, account and child policy.

    An ``unknown`` answer says why: the CLI is not installed, the listing did not finish in
    ``_MODEL_LIST_TIMEOUT`` seconds, it printed more than ``_MODEL_LIST_MAX_BYTES``, its
    standard error could not be read whole, the CLI failed, or what it printed is not a
    complete, recognized model list. A complete listing is read whatever the CLI wrote to its
    standard error (agy reports its progress there); that text is never given as a reason, since
    it can name the signed-in account. A configuration refusal is raised.
    """
    from lionhub.agent.child_sandbox import resolve_child_sandbox, with_profile_deny_read
    from lionhub.agent.subscription_accounts import resolve_leg_account
    from lionhub.providers.model_availability import ModelAvailability

    def unknown(reason: str) -> ModelAvailability:
        return ModelAvailability(model, "unknown", reason)

    if not AGY_CLI:
        return unknown("the Antigravity CLI 'agy' was not found")
    output = bytearray()
    wrote_stderr = False

    def receive(chunk: bytes) -> None:
        if len(output) + len(chunk) > _MODEL_LIST_MAX_BYTES:
            raise _ListingRefusedError(
                f"the model listing printed more than {_MODEL_LIST_MAX_BYTES // 1024} KiB"
            )
        output.extend(chunk)

    def clean_exit(stderr: str, incomplete: str | None) -> None:
        nonlocal wrote_stderr
        wrote_stderr = bool(stderr)
        if incomplete:
            raise _ListingRefusedError(
                f"the CLI's standard error could not be read whole ({incomplete})"
            )

    refuse_heavy_confinement_at_light(
        profile.get("workload", DEFAULT_WORKLOAD), profile.get("confinement")
    )
    try:
        async with asyncio.timeout(_MODEL_LIST_TIMEOUT):
            leg = resolve_leg_account(
                "gemini_code", account=profile.get("account"), codex_home=profile.get("codex_home")
            )
            reads = profile.get("deny_read", ())
            if reads:
                with_profile_deny_read(resolve_child_sandbox(None), reads)
            workspace = Path.cwd()
            workload = profile.get("workload", DEFAULT_WORKLOAD)
            command = _confined_agy_argv(
                AGY_CLI,
                workspace=workspace,
                profile_deny_read=tuple(reads),
                yolo=bool(profile.get("yolo") or profile.get("bypass")),
                read_only=bool(profile.get("read_only")),
                argv=lambda native: _agy_models_args(native, profile),
            )
            async with contextlib.aclosing(
                ndjson_from_cli(
                    command,
                    cwd=workspace,
                    engine="gemini",
                    workload=workload,
                    env=leg.env if leg else None,
                    secret_fill_skip=leg.secret_fill_skip if leg else frozenset(),
                    auth_env=GEMINI_AUTH_ENV,
                    select_login=_agy_login,
                    on_clean_exit=clean_exit,
                    _stdout_chunk=receive,
                )
            ) as stream:
                async for _ in stream:
                    pass
    except ConfigurationError:
        # Profile inspection reports a configuration refusal to the caller.
        raise
    except TimeoutError:
        return unknown(f"the model listing did not finish within {_MODEL_LIST_TIMEOUT:g} seconds")
    except _ListingRefusedError as exc:
        return unknown(str(exc))
    except CLIExitError as exc:
        # The CLI's standard error can name the signed-in account, so only the status is given.
        return unknown(f"the model listing failed (the CLI exited with status {exc.returncode})")
    except Exception as exc:
        # A CLI that cannot be started or read leaves model availability unknown. Only the
        # exception's type is given: its text can carry the CLI's output or a path.
        return unknown(f"the model listing failed ({type(exc).__name__})")
    try:
        answer = _listed_model_availability(bytes(output), model)
    except (ValueError, RecursionError):
        # Not JSON, or a field given twice.
        answer = "unknown"
    if answer == "available":
        return ModelAvailability(model, "available", "the account's model list names it")
    if answer == "unavailable":
        return ModelAvailability(
            model, "unavailable", "the account's model list, read now, does not name it"
        )
    if wrote_stderr:
        return unknown(
            "the CLI wrote to its standard error, and what it printed is not a complete, "
            "recognized model list"
        )
    return unknown("what the CLI printed is not a complete, recognized model list")


def _agy_login(env: Mapping[str, str]) -> Login:
    """The one login the CLI would use, for the ``child_env`` allow-list.

    The CLI reads ``GEMINI_API_KEY`` only when ``modelProvider`` in its own settings file is
    ``gemini`` (https://antigravity.google/docs/cli/installation).
    """
    home = env.get("HOME") or str(Path.home())
    path = Path(home) / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        settings = {}
    except (OSError, ValueError, RecursionError) as exc:
        # Only the type: a parse error can quote the file.
        raise ConfigurationError(
            "child_env mode allow-list cannot tell which login Antigravity CLI would use: "
            f"{path} could not be read ({type(exc).__name__})."
        ) from None
    provider = settings.get("modelProvider") if isinstance(settings, dict) else None
    return select_antigravity_login(env, api_key=provider == "gemini")


async def _ndjson_from_cli(request: GeminiCodeRequest):
    if AGY_CLI is None:
        raise RuntimeError(
            "Antigravity CLI 'agy' not found. Install it and sign in "
            "(it installs to ~/.local/bin/agy). On macOS, sign in as shown at "
            f"{_AGY_SIGN_IN_DOCS}"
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
            env=request.env,
            auth_env=GEMINI_AUTH_ENV,
            select_login=_agy_login,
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


@GeminiCodeConfigs.CLI._declare
class GeminiCLIEndpoint(AgenticHandlersMixin, AgenticEndpoint):
    transport_arg_keys = _GEMINI_HANDLER_PARAMS
    _handler_params = _GEMINI_HANDLER_PARAMS
    _handler_kwarg = "gemini_handlers"
    _request_model = GeminiCodeRequest
    _filter_model_fields = False
    _runtime_state_fields = ("env", "output_dir")
    # --conversation <id> continues the conversation agy reported.
    continues_natively = True
    continuation_fields = ("resume", "continue_recent")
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
            failure = classify_provider_error(
                "\n".join(said) or "Antigravity session failed",
                status=session.error_status,
            )
            failure.provider_session_id = session.session_id or None
            raise failure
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
