# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
import shutil
import stat
import tempfile
from collections.abc import AsyncIterator, Callable, Mapping
from copy import deepcopy
from pathlib import Path
from textwrap import shorten
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from lionagi import ln
from lionagi._provider_errors import (
    ProviderError,
    classify_provider_error,
)
from lionagi.libs.path_safety import check_add_dirs_safe as check_add_dir_entries_safe
from lionagi.libs.path_safety import check_path_safe
from lionagi.libs.path_safety import contain_paths_in_root as contain_paths_in_repo
from lionagi.ln.concurrency.utils import maybe_await
from lionagi.service.connections.agentic_endpoint import AgenticEndpoint
from lionagi.service.connections.endpoint_config import EndpointConfig
from lionagi.service.types.cli_session import CLISession
from lionagi.service.types.stream_chunk import StreamChunk
from lionagi.utils import to_dict
from lionhub.providers._agentic_handlers import AgenticHandlersMixin
from lionhub.providers._child_environment import chosen_names, list_applies, with_child_values
from lionhub.providers._cli_runtime_fields import ChildEnvironment, SecretFillSkip, SpawnCallback
from lionhub.providers._cli_subprocess import (
    _cli_field_options,
    _name_reads_as_credential,
    _resolve_cli_path,
    build_declarative_cli_args,
    claude_code_auth_env,
    declarative_cli_flags,
    discover_cli,
    message_entries,
    ndjson_from_cli,
    print_readable,
    redact_runtime_fields_in_place,
    refuse_oversized_command,
    refuse_text_strict_utf8_cannot_encode,
    resolve_cli_workspace,
)
from lionhub.providers._cli_subprocess import (
    make_cli_flag as _cli,
)
from lionhub.providers._subagent_admission import (
    DEFAULT_WORKLOAD,
    SubagentWorkload,
    refuse_heavy_confinement_at_light,
)
from lionhub.providers.model_spec import _clamp_claude_effort

from ._child_env import ClaudeLaunch, setting_sources

# CONTEXT_WINDOWS is defined in ._config and re-exported here.
from ._config import CLAUDE_CODE_CONTEXT_WINDOWS as CONTEXT_WINDOWS  # noqa: F401
from ._config import ClaudeCodeConfigs

try:
    from json_repair import repair_json as _repair_json

    def _claude_tail_repair(buf: str) -> dict | None:
        fixed = _repair_json(buf)
        return json.loads(fixed) if fixed else None

except ImportError:
    _claude_tail_repair = None

HAS_CLAUDE_CODE_CLI, CLAUDE_CLI = discover_cli("claude")

#: The variables a child reads its temporary directory from, pointed at a run's scratch directory.
_SCRATCH_TEMP_VARIABLES: tuple[str, ...] = ("TMPDIR", "TMP", "TEMP")


def resolve_claude_cli() -> str | None:
    """The claude binary to spawn, resolved now rather than at import.

    The module-level constants freeze whatever was true when this module was
    first imported. A long-lived process (an MCP bridge, a Studio daemon) that
    imported while the CLI was missing — or before PATH/HOME were corrected —
    would otherwise refuse every request for its whole lifetime. A successful
    result is cached back onto the module constants so the spawn path stays a
    plain lookup once it has resolved.

    This function is the seam, and ``CLAUDE_CLI`` is only its cache: a test
    that needs the CLI to look absent must patch THIS, because setting the
    constant to None is precisely what triggers re-discovery.

    A cached hit is NOT re-validated. If the binary is deleted or moved after
    a successful resolve, the spawn fails loudly with the path in the error and
    clears on restart — unlike the miss this function exists to fix, which was
    silent and permanent. Re-validating every call would mean a stat (or a PATH
    walk) per spawn and, more importantly, would break the cross-adapter
    contract that stubs a nonexistent binary path onto each provider module
    (``tests/providers/test_cli_adapter_error_conformance.py``): claude alone
    would then need the real CLI installed to run those tests.

    Two scope limits follow from that, and both are deliberate:

    ``PATH`` wins over the fallback dirs *within one discovery*, not against a
    warm cache. Once this has resolved, a later ``PATH`` change does not move
    the answer for the life of the process — see the paragraph above for why
    re-validation is not free.

    Discovery reads the PARENT process environment, never a request's. A
    ``ClaudeCodeRequest`` carries the complete environment for the CHILD, but
    resolving the executable against a request-supplied ``PATH`` would let the
    contents of a request decide which binary this process executes. The child
    gets its environment; choosing the program does not belong to it.
    """
    global HAS_CLAUDE_CODE_CLI, CLAUDE_CLI
    if CLAUDE_CLI:
        return CLAUDE_CLI
    HAS_CLAUDE_CODE_CLI, CLAUDE_CLI = discover_cli("claude")
    return CLAUDE_CLI


def claude_cli_search_locations() -> str:
    """Where the claude lookup actually looked, for an unavailability message.

    Shared by every caller that reports the CLI missing. Installs differ per
    machine, so an error naming only "PATH and the fallback dirs" sends the
    reader to check the wrong PATH — the one in their shell rather than the one
    this process inherited.
    """
    from lionhub.providers._cli_subprocess import cli_fallback_bin_dirs

    return (
        f"not on PATH ({os.environ.get('PATH', '')!r}) and not in the fallback "
        f"dirs ({', '.join(str(d) for d in cli_fallback_bin_dirs())})"
    )


log = logging.getLogger("claude-cli")


# --------------------------------------------------------------------------- types
ClaudePermissionMode = Literal[
    "default",
    "acceptEdits",
    "plan",
    "dontAsk",
    "bypassPermissions",
]
# Backward-compat alias
ClaudePermission = ClaudePermissionMode

ClaudeEffort = Literal["low", "medium", "high", "xhigh", "max"]
ClaudeOutputFormat = Literal["text", "json", "stream-json"]
ClaudeInputFormat = Literal["text", "stream-json"]


__all__ = ("ClaudeCodeRequest", "stream_claude_code_cli", "ClaudeCodeCLIEndpoint")

#: The most input the Claude Code CLI reads from a pipe, in bytes. Its documentation states the
#: cap as 10 MB ("Piped stdin is capped at 10MB"); past it the CLI exits with an error after the
#: process has started, so the request refuses first.
CLAUDE_MAX_PIPED_INPUT_BYTES = 10_000_000


# --------------------------------------------------------------------------- flag metadata
# json_schema_extra-driven CLI flag protocol — see docs/internals/runtime.md.


# --------------------------------------------------------------------------- request model
#: The tools a ``light`` Claude Code agent runs without: every built-in that writes a file.
LIGHT_DISALLOWED_TOOLS = ("Edit", "Write", "NotebookEdit")


_CLI_PATH_FIELDS = frozenset(
    {"system_prompt_file", "append_system_prompt_file", "mcp_config", "settings", "add_dir"}
)


def _unencodable_claude_text(value: str, what: str) -> ValueError | None:
    """Return a value-free refusal without retaining the codec's input-bearing error."""
    try:
        str.__str__(value).encode("utf-8")
    except UnicodeEncodeError:
        return refuse_text_strict_utf8_cannot_encode(what, "Claude Code CLI")
    return None


class ClaudeCodeRequest(BaseModel):
    """Configuration + prompt for a Claude Code CLI invocation."""

    model_config = ConfigDict(hide_input_in_errors=True)

    # ── prompt (always required) ──────────────────────────────────
    prompt: str = Field(description="The prompt for Claude Code")

    # ── session management (order 10–19) ──────────────────────────
    continue_conversation: bool = Field(
        default=False, **_cli_field_options("--continue", 10, "bool")
    )
    resume: str | None = Field(default=None, **_cli_field_options("--resume", 11))
    session_id: str | None = Field(default=None, **_cli_field_options("--session-id", 12))
    name: str | None = Field(default=None, **_cli_field_options("--name", 13))
    fork_session: bool = Field(default=False, **_cli_field_options("--fork-session", 14, "bool"))

    # ── model & runtime (order 20–29) ─────────────────────────────
    # Bare "sonnet" is pinned to Sonnet 5.5 — see _pin_sonnet_alias.
    model: Literal["sonnet", "opus", "haiku"] | str | None = Field(
        default="claude-sonnet-5-5", **_cli_field_options("--model", 20)
    )
    effort: ClaudeEffort | None = Field(default=None, **_cli_field_options("--effort", 21))
    fallback_model: str | None = Field(default=None, **_cli_field_options("--fallback-model", 22))
    # max_turns is special-cased (+1 offset) — no _cli metadata
    max_turns: int | None = None
    max_budget_usd: float | None = Field(default=None, **_cli_field_options("--max-budget-usd", 24))

    # ── system prompt (order 30–39) ───────────────────────────────
    system_prompt: str | None = Field(default=None, **_cli_field_options("--system-prompt", 30))
    system_prompt_file: str | Path | None = Field(
        default=None, **_cli_field_options("--system-prompt-file", 31)
    )
    append_system_prompt: str | None = Field(
        default=None, **_cli_field_options("--append-system-prompt", 32)
    )
    append_system_prompt_file: str | Path | None = Field(
        default=None, **_cli_field_options("--append-system-prompt-file", 33)
    )

    # ── permissions (order 40–49) ─────────────────────────────────
    # permission_mode is special-cased — no _cli metadata
    permission_mode: ClaudePermissionMode | None = None
    allow_dangerously_skip_permissions: bool = Field(
        default=False, **_cli_field_options("--allow-dangerously-skip-permissions", 40, "bool")
    )
    allowed_tools: list[str] | None = Field(
        default=None, **_cli_field_options("--allowedTools", 42, "list_args")
    )
    disallowed_tools: list[str] | None = Field(
        default=None, **_cli_field_options("--disallowedTools", 43, "list_args")
    )
    tools: list[str] | str | None = Field(
        default=None,
        description="Restrict available tools with a list, a comma-separated string, or 'default'",
        json_schema_extra={**_cli("--tools", 44), "cli_list_separator": ","},
    )
    permission_prompt_tool_name: str | None = Field(
        default=None, **_cli_field_options("--permission-prompt-tool", 45)
    )

    # ── MCP (order 50–59) ─────────────────────────────────────────
    mcp_config: str | Path | None = Field(default=None, **_cli_field_options("--mcp-config", 50))
    strict_mcp_config: bool = Field(
        default=False, **_cli_field_options("--strict-mcp-config", 51, "bool")
    )
    # Legacy: if set and mcp_config is absent, serialised to --mcp-config JSON.
    # None-vs-{} is a deliberate invariant — see docs/internals/runtime.md.
    mcp_servers: dict[str, Any] | None = Field(default=None, exclude=True)

    # ── agents (order 60–69) ──────────────────────────────────────
    agent: str | None = Field(default=None, **_cli_field_options("--agent", 60))
    agents: dict[str, Any] | None = Field(
        default=None, **_cli_field_options("--agents", 61, "json_value")
    )

    # ── workspace (order 70–79) ───────────────────────────────────
    repo: Path = Field(default_factory=Path.cwd, exclude=True)
    ws: str | None = Field(default=None, exclude=True)
    add_dir: list[str] | None = Field(
        default=None, **_cli_field_options("--add-dir", 70, "list_args")
    )
    # worktree is special-cased (bool vs str) — no _cli metadata
    worktree: str | bool | None = Field(default=None, exclude=True)

    # ── process (runtime-only, never rendered as CLI args) ─────────
    env: ChildEnvironment = None
    on_spawn: SpawnCallback = None
    secret_fill_skip: SecretFillSkip = frozenset()

    # ── features (order 80–89) ────────────────────────────────────
    chrome: bool | None = Field(
        default=None, **_cli_field_options("--chrome", 80, "bool_pair", neg_flag="--no-chrome")
    )
    disable_slash_commands: bool = Field(
        default=False, **_cli_field_options("--disable-slash-commands", 81, "bool")
    )
    no_session_persistence: bool = Field(
        default=False, **_cli_field_options("--no-session-persistence", 82, "bool")
    )

    # ── output (order 90–99) ──────────────────────────────────────
    output_format: ClaudeOutputFormat = Field(default="stream-json", exclude=True)
    input_format: ClaudeInputFormat | None = Field(
        default=None, **_cli_field_options("--input-format", 91)
    )
    # Named json_schema_output to avoid shadowing Pydantic's json_schema
    json_schema_output: dict[str, Any] | str | None = Field(
        default=None, **_cli_field_options("--json-schema", 92, "json_value")
    )
    include_partial_messages: bool = Field(
        default=False, **_cli_field_options("--include-partial-messages", 93, "bool")
    )

    # ── settings & debug (order 100–109) ──────────────────────────
    settings: str | Path | None = Field(default=None, **_cli_field_options("--settings", 100))
    setting_sources: str | None = Field(
        default=None, **_cli_field_options("--setting-sources", 101)
    )
    betas: list[str] | None = Field(default=None, **_cli_field_options("--betas", 102, "list_args"))
    # debug is special-cased (bool vs str) — no _cli metadata
    debug: str | bool | None = Field(default=None, exclude=True)

    # ── lionagi internal (never become CLI flags) ─────────────────
    auto_finish: bool = Field(
        default=False,
        exclude=True,
        description=(
            "Resume the same saved session once for a final answer after an empty successful result"
        ),
    )
    verbose_output: bool = Field(default=False, exclude=True)
    cli_display_theme: Literal["light", "dark"] = Field(default="light", exclude=True)
    cli_include_summary: bool = Field(default=False, exclude=True)
    workload: SubagentWorkload = Field(
        default=DEFAULT_WORKLOAD,
        exclude=True,
        description=(
            "'light' removes the Edit, Write and NotebookEdit tools and counts against the "
            "total and claude agent caps; Bash stays. Unless the child sandbox is disabled, "
            "Bash runs inside Claude Code's sandbox, which refuses reads of credential "
            "locations and writes outside the working directory and toolchain caches; it "
            "does not stop a command from starting other agents. 'heavy' (the default) keeps "
            "the configured tools and also counts against the heavy cap."
        ),
    )
    confinement: SubagentWorkload | None = Field(
        default=None,
        exclude=True,
        description=(
            "The tool class when it is set apart from the admission class: 'light' removes "
            "the file-writing tools as that workload would, and `workload` then sets only the "
            "caps the agent counts against. None (the default) follows `workload`."
        ),
    )

    @model_validator(mode="after")
    def _refuse_heavy_confinement_at_light(self):
        refuse_heavy_confinement_at_light(self.workload, self.confinement)
        return self

    child_sandbox: dict[str, Any] | None = Field(
        default=None,
        exclude=True,
        description=(
            "Resolved sandbox policy as a plain dict (see ChildSandboxPolicy.to_dict). "
            "None resolves the default policy when the command line is built."
        ),
    )
    scratch_dir: SkipJsonSchema[str | None] = Field(
        default=None,
        exclude=True,
        repr=False,
        description=(
            "This run's scratch directory (an `li agent` run whose profile declares "
            "`scratch`): the one write root added to the child sandbox's policy, and the "
            "child's TMPDIR, TMP and TEMP. None adds nothing."
        ),
    )
    output_dir: SkipJsonSchema[str | None] = Field(
        default=None,
        exclude=True,
        repr=False,
        description=(
            "A written graph node's output directory, outside its working directory: added "
            "to the child sandbox's write roots, so Bash and the file tools may both write "
            "there. None adds nothing."
        ),
    )
    sandbox_launch_profile: SkipJsonSchema[str | None] = Field(
        default=None,
        exclude=True,
        repr=False,
        description=(
            "The agent profile this launch is for. A stored child_sandbox policy naming a "
            "profile gets that profile's read exemption only when it is this one. The endpoint "
            "sets it from the profile its launcher bound, never from configuration or a saved "
            "branch; None applies no exemption."
        ),
    )
    profile_deny_read: SkipJsonSchema[tuple[str, ...]] = Field(
        default=(),
        exclude=True,
        description=(
            "The agent profile's deny_read entries, added to the child sandbox's unreadable "
            "list after every exemption. A request that names any while the sandbox is off is "
            "refused."
        ),
    )
    profile_read_roots: SkipJsonSchema[tuple[str, ...] | None] = Field(
        default=None,
        exclude=True,
        description=(
            "The agent profile's read_roots, None when it names none. With them the child runs "
            "with reads denied by default (ADR-0041 Amendment 16): only when the user settings "
            "declare child_sandbox.single_tenant_uid and the binary has a passing read record, "
            "with Bash alone and no MCP server."
        ),
    )
    read_temp_dir: SkipJsonSchema[str | None] = Field(
        default=None,
        exclude=True,
        repr=False,
        description=(
            "The private directory a child confined to read_roots is given as "
            "CLAUDE_CODE_TMPDIR when the run has no scratch directory; the spawn makes it and "
            "removes it when the child ends."
        ),
    )
    carried_deny: SkipJsonSchema[tuple[str, ...]] = Field(
        default=(),
        exclude=True,
        description=(
            "Permission deny rules carried from a hooks file named when the leg was submitted, "
            "already rendered for this leg. They join the one --settings value as "
            "permissions.deny, whether the child sandbox is on or off."
        ),
    )

    # Legacy fields (kept for backward compat, unused in CLI args)
    mcp_tools: list[str] = Field(default_factory=list, exclude=True)
    max_thinking_tokens: int | None = Field(default=None, exclude=True)

    # ── validators ────────────────────────────────────────────────

    @field_validator("model", mode="before")
    def _pin_sonnet_alias(cls, v):
        return "claude-sonnet-5-5" if v == "sonnet" else v

    @field_validator("permission_mode", mode="before")
    def _norm_perm(cls, v):
        if v in {
            "dangerously-skip-permissions",
            "--dangerously-skip-permissions",
        }:
            return "bypassPermissions"
        return v

    @field_validator("add_dir", mode="before")
    def _norm_add_dir(cls, v):
        if isinstance(v, str):
            return [v]
        return v

    @field_validator("add_dir", mode="after")
    @classmethod
    def _validate_add_dir(cls, v):
        if v is None:
            return v
        return check_add_dir_entries_safe(v, "add_dir")

    @field_validator(
        "system_prompt_file",
        "append_system_prompt_file",
        "mcp_config",
        "settings",
        mode="before",
    )
    @classmethod
    def _validate_path_fields(cls, v, info: ValidationInfo):
        if v is None:
            return v
        if info.field_name in {"mcp_config", "settings"} and isinstance(v, str):
            if str.__str__(v).lstrip().startswith("{"):
                invalid = False
                try:
                    json.loads(str.__str__(v))
                except (ValueError, RecursionError):
                    invalid = True
                if invalid:
                    raise ValueError(f"{info.field_name} contains invalid inline JSON")
                return v
        check_path_safe(str(v), "system_prompt_file/append_system_prompt_file/mcp_config/settings")
        return v

    @model_validator(mode="before")
    def _validate_message_prompt(cls, data):
        # First, before anything here can raise: this validator holds the whole
        # raw input, and pydantic quotes a failing validator's input verbatim.
        redact_runtime_fields_in_place(data)
        if not isinstance(data, Mapping):
            # Pydantic reports input that is not a mapping as a model_type error.
            return data
        if "prompt" in data and data["prompt"]:
            return data

        # An empty one-shot iterable is truthy until it is read, so emptiness is
        # checked again on the entries.
        if not (msg := data.get("messages")) or not (msg := message_entries(msg)):
            raise ValueError("messages may not be empty")
        resume = data.get("resume")
        continue_conversation = data.get("continue_conversation")

        prompt = ""

        # 1. if resume or continue_conversation, use the last message
        if resume or continue_conversation:
            continue_conversation = True
            prompt = msg[-1]["content"]
            if isinstance(prompt, dict | list):
                prompt = ln.json_dumps(prompt)

        # 2. else, use entire messages except system message
        else:
            prompts = []
            continue_conversation = False
            for message in msg:
                if message["role"] != "system":
                    content = message["content"]
                    prompts.append(
                        ln.json_dumps(content) if isinstance(content, dict | list) else content
                    )

            prompt = "\n".join(prompts)

        data_: dict[str, Any] = dict(
            prompt=prompt,
            resume=resume,
            continue_conversation=bool(continue_conversation),
        )

        # 4. extract system prompt if available
        if msg[0]["role"] == "system":
            if resume or continue_conversation:
                # Continued session: pass as system_prompt (--system-prompt)
                data_["system_prompt"] = msg[0]["content"]
            else:
                # Fresh session: append to Claude Code's built-in prompt
                data_.setdefault("append_system_prompt", msg[0]["content"])

        if "append_system_prompt" in data and data["append_system_prompt"]:
            data_["append_system_prompt"] = str(data.get("append_system_prompt"))

        data_.update(data)
        return data_

    @model_validator(mode="after")
    def _check_constraints(self):
        # Session flag constraints
        if self.resume:
            self.continue_conversation = False
        if self.fork_session and not (self.resume or self.continue_conversation):
            raise ValueError("--fork-session requires --resume or --continue")

        # Permission flag mutual exclusivity
        if self.allow_dangerously_skip_permissions and self.permission_mode == "bypassPermissions":
            raise ValueError(
                "allow_dangerously_skip_permissions and "
                "permission_mode='bypassPermissions' are mutually exclusive"
            )

        # System prompt mutual exclusivity
        if self.system_prompt and self.system_prompt_file:
            raise ValueError("--system-prompt and --system-prompt-file are mutually exclusive")

        # Workspace bounds check for bypassPermissions
        if self.permission_mode == "bypassPermissions":
            repo_resolved = _resolve_cli_path(self.repo, "working directory")
            cwd_resolved = _resolve_cli_path(self.cwd(), "workspace")
            outside = False
            try:
                cwd_resolved.relative_to(repo_resolved)
            except ValueError:
                outside = True
            if outside:
                raise ValueError(
                    "With bypassPermissions, workspace must be within repository bounds."
                ) from None

        # Repo-containment on write-target path fields; add_dir is excluded
        # (read-only grant, validated separately) — see docs/internals/runtime.md.
        repo_root = _resolve_cli_path(self.repo, "working directory")
        for fname, fval in (
            ("system_prompt_file", self.system_prompt_file),
            ("append_system_prompt_file", self.append_system_prompt_file),
            ("mcp_config", self.mcp_config),
            ("settings", self.settings),
        ):
            if fval is not None and not (
                fname in {"mcp_config", "settings"}
                and isinstance(fval, str)
                and str.__str__(fval).lstrip().startswith("{")
            ):
                contain_paths_in_repo([str(fval)], repo_root, fname)

        return self

    # ── workspace path ────────────────────────────────────────────

    def cwd(self) -> Path:
        return resolve_cli_workspace(self.repo, self.ws)

    # ── CLI command builder ───────────────────────────────────────

    def _prompt_on_stdin(self) -> bool:
        """Whether the prompt is written to the CLI's stdin rather than passed as an argument.

        It is, unless the input format is ``stream-json``: that format reads JSON messages from
        stdin, so there the prompt stays an argument.
        """
        return self.input_format != "stream-json"

    def as_cmd_args(
        self,
        mcp_servers_file: str | Path | None = None,
        *,
        launch: ClaudeLaunch | None = None,
        settings_file: Path | None = None,
    ) -> list[str]:
        """Build argument list for the Claude Code CLI.

        *launch* is told which settings files the child loads and its ``--settings`` value. With
        *settings_file* the list names that file instead of the value, and the caller writes it.

        ``mcp_servers_file`` is where the caller wrote a non-empty ``mcp_servers`` set; the
        list then names that file. Without it the set is rendered inline, which puts every
        header and ``env`` value it holds on the command line.

        The prompt is not in the list unless the input format is ``stream-json``: ``-p`` then
        stands alone and the CLI reads the prompt from stdin, where the CLI's own cap
        (``CLAUDE_MAX_PIPED_INPUT_BYTES``) applies. A command line holds far less, and a long
        history passed there fails the spawn before any turn runs.
        """
        # Path arguments may contain POSIX surrogateescaped bytes; text that the
        # CLI must decode, including the stdin prompt, must be strict UTF-8.
        failure = _unencodable_claude_text(self.prompt, "The prompt")
        if failure is not None:
            raise failure
        for name, field in type(self).model_fields.items():
            extra = field.json_schema_extra
            if not isinstance(extra, dict) or "cli_flag" not in extra:
                continue
            value = getattr(self, name)
            if name in _CLI_PATH_FIELDS and not (
                name in {"mcp_config", "settings"}
                and isinstance(value, str)
                and str.__str__(value).lstrip().startswith("{")
            ):
                continue
            if isinstance(value, str):
                failure = _unencodable_claude_text(value, f"The {name} value")
                if failure is not None:
                    raise failure
            elif extra.get("cli_kind") == "list_args" and isinstance(value, list):
                for index, item in enumerate(value, start=1):
                    if isinstance(item, str):
                        failure = _unencodable_claude_text(item, f"The {name} entry {index}")
                        if failure is not None:
                            raise failure
        for name in ("worktree", "debug"):
            value = getattr(self, name)
            if isinstance(value, str):
                failure = _unencodable_claude_text(value, f"The {name} value")
                if failure is not None:
                    raise failure

        args: list[str] = ["-p"]
        if not self._prompt_on_stdin():
            args.append(self.prompt)
        args.extend(["--output-format", self.output_format])

        updates: dict[str, Any] = {}
        if (self.confinement or self.workload) == "light":
            # Read once and rendered as one list: the declarative renderer emits the flag a
            # single time, and a second --disallowedTools would depend on how the CLI merges.
            denied = list(self.disallowed_tools or [])
            denied += [t for t in LIGHT_DISALLOWED_TOOLS if t not in denied]
            updates["disallowed_tools"] = denied
        if self.profile_read_roots is not None:
            # Bash alone: on the release a read record measured, the Read tool ignored the read
            # rules and Glob and Grep were missing (ADR-0041 Amendment 16). An MCP server runs
            # outside the sandbox, so none is started.
            if self.mcp_config or self.mcp_servers:
                from lionhub.agent.child_sandbox import read_roots_refusal

                raise read_roots_refusal(
                    None,
                    "an MCP server runs outside the sandbox, so its reads are not held to the "
                    "roots, and a Claude Code child confined to them is started with none",
                )
            updates["tools"] = ["Bash"]
            updates["strict_mcp_config"] = True
        # One --settings carries the caller's own settings and the sandbox block. The renderer
        # must not emit a second one, and a policy that cannot be applied refuses here, before
        # anything launches.
        sandbox_settings = self._child_sandbox_settings()
        if sandbox_settings is not None:
            from lionhub.agent.child_sandbox import _child_setting_sources

            updates["settings"] = None
            updates["setting_sources"] = _child_setting_sources(self.setting_sources)
        elif self.carried_deny:
            updates["settings"] = self._with_carried_deny(self.settings)
        source = self.model_copy(update=updates) if updates else self
        if launch is not None:
            launch.sources = setting_sources(source.setting_sources)
            launch.settings = sandbox_settings or source.settings
        if settings_file is not None:
            source = source.model_copy(update={"settings": None})
            sandbox_settings = str(settings_file)
        args.extend(source._build_declarative_args())
        if sandbox_settings is not None:
            args.extend(["--settings", sandbox_settings])

        # permission_mode → --dangerously-skip-permissions OR --permission-mode
        if self.permission_mode:
            if self.permission_mode == "bypassPermissions":
                args.append("--dangerously-skip-permissions")
            else:
                args.extend(["--permission-mode", self.permission_mode])

        # max_turns → +1 offset (CLI counts agentic turns differently)
        if self.max_turns is not None:
            args.extend(["--max-turns", str(self.max_turns + 1)])

        # worktree → True emits bare flag, str emits flag + name
        if self.worktree is not None and self.worktree is not False:
            if isinstance(self.worktree, str):
                args.extend(["--worktree", self.worktree])
            else:
                args.append("--worktree")

        # debug → True emits bare flag, str emits flag + categories
        if self.debug:
            if isinstance(self.debug, str):
                args.extend(["--debug", self.debug])
            else:
                args.append("--debug")

        # `is not None` (not truthiness) — an explicit {} must still force
        # zero MCP servers rather than falling back to CLI discovery.
        if self.mcp_servers is not None and not self.mcp_config:
            if mcp_servers_file is not None and self.mcp_servers:
                args.extend(["--mcp-config", str(mcp_servers_file)])
            else:
                args.extend(
                    [
                        "--mcp-config",
                        json.dumps({"mcpServers": self.mcp_servers}),
                    ]
                )

        # model default – always emit
        if "--model" not in args:
            args.extend(["--model", self.model or "claude-sonnet-5-5"])

        # always verbose for structured stream output
        args.append("--verbose")
        return args

    def _child_sandbox_settings(self) -> str | None:
        """The ``--settings`` value that confines the child, or None when the sandbox is off.

        An unset ``child_sandbox`` resolves the default policy, so no launch path is left
        uncovered. A configuration problem, an unreadable existing settings value, a host with
        no sandbox backend or a CLI older than the supported floor raises ``ConfigurationError``:
        nothing starts unconfined. The backend check and the version probe run only when the
        policy is enabled.
        """
        from lionhub.agent.child_sandbox import (
            _output_dir_root,
            _refuse_a_home_workspace,
            _sandbox_off_refusal,
            admit_claude_read_roots,
            check_claude_cli_floor,
            check_sandbox_backend,
            claude_settings_argument,
            effective_policy,
            policy_from_dict,
            read_roots_refusal,
            resolve_child_sandbox,
            with_profile_deny_read,
        )

        if self.child_sandbox is None:
            policy = resolve_child_sandbox(None)
        else:
            # A stored policy is read back from run files on resume, so it is resolved again
            # against the global settings now: it can add denials, never remove one, and the
            # global switch decides whether the sandbox applies. Its profile chooses an
            # exemption only when it is the profile the launcher bound.
            stored = policy_from_dict(self.child_sandbox)
            policy = effective_policy(stored, launch_profile=self.sandbox_launch_profile)
            if not stored.enabled and policy.enabled:
                log.warning(
                    "child_sandbox: the stored policy turns the sandbox off but the global "
                    "settings do not; the child runs under the global policy"
                )
        # Refuses a request that names entries while the sandbox is off: nothing would hold them.
        policy = with_profile_deny_read(policy, self.profile_deny_read)
        if not policy.enabled:
            if self.profile_read_roots is not None:
                # Nothing else holds the roots: refused, never launched with reads unconfined.
                raise _sandbox_off_refusal(None, "read_roots")
            return None
        scratch = self._scratch_root()
        if scratch is not None:
            # Added here, after the stored policy is resolved again: ``effective_policy`` keeps
            # only the write roots the settings allow, and this one belongs to the run alone.
            policy = dataclasses.replace(policy, allow_write=(*policy.allow_write, scratch))
        if self.output_dir:
            # Added after the stored policy is resolved again, as the scratch directory is: the
            # node's output directory belongs to this run alone.
            output = _output_dir_root(self.output_dir)
            policy = dataclasses.replace(policy, allow_write=(*policy.allow_write, output))
        _refuse_a_home_workspace(self.cwd(), self.env, enabled=True)
        check_sandbox_backend()
        binary = resolve_claude_cli()
        if binary:
            check_claude_cli_floor(binary)
        read_temp = None
        if self.profile_read_roots is not None:
            # Checked again at every launch, a resumed one included: the binary may have been
            # replaced, or the declaration withdrawn, since the run was admitted.
            admit_claude_read_roots(None, policy, binary=binary, workspace=self.cwd())
            read_temp = self._read_temp_root()
            if read_temp is None:
                raise read_roots_refusal(
                    None,
                    "the child has no temporary directory of its own to be given as "
                    "CLAUDE_CODE_TMPDIR",
                )
        existing = self.settings
        # A settings path is read against the workspace the child runs in; inline JSON has no base.
        base_dir = None
        if existing:
            # ``str.__str__`` reads the text itself, as the field validator does.
            text = str.__str__(existing) if isinstance(existing, str) else str(existing)
            if not text.lstrip().startswith("{"):
                base_dir = self.cwd()
        value = claude_settings_argument(policy, existing, base_dir, self.cwd())
        if read_temp is not None:
            value = self._with_read_rules(value, policy, read_temp)
        return self._with_carried_deny(value) if self.carried_deny else value

    def _with_read_rules(self, value: str, policy: Any, temp: str) -> str:
        """The inline-JSON ``--settings`` ``value`` with the sandbox's read rules replaced by those
        of a launch confined to the profile's roots (``launch_read_rules``), ``temp`` being the
        child's ``CLAUDE_CODE_TMPDIR``."""
        from lionhub.providers.anthropic.claude_read_probe import launch_read_rules

        data = json.loads(value)
        data["sandbox"]["filesystem"].update(
            launch_read_rules(
                self.profile_read_roots or (),
                cwd=str(self.cwd()),
                write_roots=policy.allow_write,
                claude_tmp=temp,
                deny_read=policy.deny_read,
            )
        )
        return json.dumps(data)

    def _read_temp_root(self) -> str | None:
        """The directory a child confined to the profile's roots is given as
        ``CLAUDE_CODE_TMPDIR``: the run's scratch directory, else the private one the spawn made
        (``read_temp_dir``), resolved; None when there is neither."""
        scratch = self._scratch_root()
        if scratch is not None:
            return scratch
        return os.path.realpath(self.read_temp_dir) if self.read_temp_dir else None

    def _launch_env(self) -> dict[str, str] | None:
        """The environment the child starts with, None to inherit this process's.

        Temporary files go to the run's scratch directory, the one place a read-only child may
        write besides its toolchain caches. A child confined to the profile's roots is also given
        its own directory as ``CLAUDE_CODE_TMPDIR``, the one its read rules grant.
        """
        child_env = self.env
        scratch = self._scratch_root()
        if scratch is not None:
            child_env = with_child_values(
                child_env, dict.fromkeys(_SCRATCH_TEMP_VARIABLES, scratch)
            )
        if self.profile_read_roots is not None:
            temp = self._read_temp_root()
            if temp is not None:
                child_env = with_child_values(child_env, {"CLAUDE_CODE_TMPDIR": temp})
        return child_env

    def _with_carried_deny(self, existing: Any) -> str:
        """``existing`` with the carried deny rules added to ``permissions.deny``, as inline JSON.

        ``existing`` is inline JSON or a path read against the workspace, as for the sandbox's
        own merge; lists gain entries and nothing already there is dropped.
        """
        from lionhub.agent.child_sandbox import _merge, _read_settings_value

        base: dict[str, Any] = {}
        if existing:
            text = str.__str__(existing) if isinstance(existing, str) else str(existing)
            base_dir = None if text.lstrip().startswith("{") else self.cwd()
            base = _read_settings_value(existing, base_dir)
        return json.dumps(_merge(base, {"permissions": {"deny": list(self.carried_deny)}}))

    def _scratch_root(self) -> str | None:
        """The run's scratch directory as a resolved path, or None when there is none to add.

        A scratch path that is a symbolic link, or not a directory, is refused: the sandbox would
        grant writes wherever it points. A path that is gone is skipped with a warning, so a
        request built for a run that has ended grants no name another process could take.
        """
        if not self.scratch_dir:
            return None
        path = os.path.abspath(os.path.expanduser(self.scratch_dir))
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            log.warning("scratch directory %s is gone; the child gets no scratch directory", path)
            return None
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            from lionagi._errors import ConfigurationError

            raise ConfigurationError(
                f"scratch directory {path} is a symbolic link or not a directory; "
                "the child is not started"
            )
        return os.path.realpath(path)

    def _build_declarative_args(self) -> list[str]:
        return build_declarative_cli_args(self)


# --------------------------------------------------------------------------- chunks & session


ClaudeSession = CLISession


class _BufferedClaudeSession(CLISession):
    # Only a text result can opt into another turn. The public session normalizes
    # missing and non-text values to the same empty string.
    explicit_empty_result = False


# --------------------------------------------------------------------------- NDJSON stream


def _write_private_mcp_servers(servers: Mapping[str, Any]) -> tuple[str, Path]:
    """Write a server set where only this user can read it; return its directory and file.

    A server set can hold a bearer token in a header or a key in a server's ``env``. Inline
    after ``--mcp-config`` it sits on the child's command line, which any local user can
    list for as long as the child runs. A path there says nothing.
    """
    directory = tempfile.mkdtemp(prefix="lionagi-claude-mcp-")
    try:
        path = Path(directory) / "mcp.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"mcpServers": servers}, handle)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return directory, path


def _mcp_server_secret_values(servers: Mapping[str, Any] | None) -> list[str]:
    """The values of a server set that a log must not echo.

    Every header value, and every ``env`` value under a name that reads as a credential.
    A header such as ``Bearer <token>`` is declared whole and by each word after the first,
    since a child can print any of them. Each declared value is also declared in the form it
    takes inside a JSON string (with and without ``\\uXXXX`` escapes of non-ASCII text), when
    that differs, since a child can print its configuration as JSON. The order is stable and
    no value is declared twice.
    """
    found: dict[str, None] = {}

    def declare(value: str) -> None:
        found.setdefault(value)
        for as_json in (json.dumps(value), json.dumps(value, ensure_ascii=False)):
            inside = as_json[1:-1]
            if inside != value:
                found.setdefault(inside)

    for server in (servers or {}).values():
        if not isinstance(server, Mapping):
            continue
        headers = server.get("headers")
        for value in headers.values() if isinstance(headers, Mapping) else ():
            if isinstance(value, str) and value.strip():
                declare(value)
                for word in value.split()[1:]:
                    declare(word)
        env = server.get("env")
        for name, value in env.items() if isinstance(env, Mapping) else ():
            if isinstance(name, str) and isinstance(value, str) and _name_reads_as_credential(name):
                declare(value)
    return list(found)


async def _ndjson_from_cli(request: ClaudeCodeRequest):
    from lionhub.agent._child_env_settings import ALLOW_LIST, resolve_child_env

    # A non-empty server set travels in a private file that lives as long as the child.
    servers_dir: str | None = None
    servers_file: Path | None = None
    if request.mcp_servers and not request.mcp_config:
        servers_dir, servers_file = _write_private_mcp_servers(request.mcp_servers)
    # A child confined to the profile's roots with no scratch directory gets a temporary
    # directory of its own, private to this user and removed when the child ends.
    read_dir: str | None = None
    # Under the child_env allow-list the settings travel in a private file too: ClaudeLaunch.
    settings_dir: str | None = None
    try:
        if resolve_child_env().mode == ALLOW_LIST and list_applies(request.env):
            settings_dir = tempfile.mkdtemp(prefix="lionagi-claude-settings-")
        if (
            request.profile_read_roots is not None
            and not request.read_temp_dir
            and request._scratch_root() is None
        ):
            read_dir = tempfile.mkdtemp(prefix="lionagi-claude-")
            request = request.model_copy(update={"read_temp_dir": read_dir})
        settings_file = None if settings_dir is None else Path(settings_dir) / "settings.json"
        async with contextlib.aclosing(
            _ndjson_from_cmd(request, servers_file, settings_file)
        ) as stream:
            async for obj in stream:
                yield obj
    finally:
        if servers_dir is not None:
            shutil.rmtree(servers_dir, ignore_errors=True)
        if read_dir is not None:
            shutil.rmtree(read_dir, ignore_errors=True)
        if settings_dir is not None:
            shutil.rmtree(settings_dir, ignore_errors=True)


# TODO: migrate create_subprocess_exec + wait_for to anyio
async def _ndjson_from_cmd(
    request: ClaudeCodeRequest, mcp_servers_file: Path | None, settings_file: Path | None = None
):
    workspace = request.cwd()
    workspace.mkdir(parents=True, exist_ok=True)
    child_env = request._launch_env()
    launch = ClaudeLaunch(
        cwd=workspace,
        chosen=chosen_names(child_env),
        # Set only for a named account, whose token is the login.
        account={n.upper() for n in request.secret_fill_skip} >= {"ANTHROPIC_API_KEY"},
    )
    cmd = [
        resolve_claude_cli(),
        *request.as_cmd_args(mcp_servers_file, launch=launch, settings_file=settings_file),
    ]
    flags = declarative_cli_flags(ClaudeCodeRequest) | {
        "-p",
        "--output-format",
        "--permission-mode",
        "--dangerously-skip-permissions",
        "--max-turns",
        "--worktree",
        "--debug",
        "--mcp-config",
        "--model",
        "--verbose",
    }
    refuse_oversized_command(cmd, "Claude Code CLI", known_flags=flags)
    stdin_data: str | None = None
    if request._prompt_on_stdin():
        stdin_data = request.prompt
        # Counted with surrogatepass so a lone surrogate adds its bytes here instead of raising
        # an error that holds the whole prompt; the spawner's strict encode refuses it.
        size = len(stdin_data.encode("utf-8", "surrogatepass"))
        if size > CLAUDE_MAX_PIPED_INPUT_BYTES:
            raise ValueError(
                f"The prompt is {size:,} bytes, past the 10 MB ({CLAUDE_MAX_PIPED_INPUT_BYTES:,} "
                "bytes) of piped input the Claude Code CLI takes. Start a new session and hand "
                "it the earlier result as a file."
            )
    # The CLI states a refusal (a session limit, say) on stdout as an error result and then exits
    # nonzero with nothing on stderr; the exit alone would read as a crash, so the result it gave
    # rides the raised error, classified.
    refusal: dict | None = None
    prepare: dict[str, Any] = {}
    if settings_file is not None:

        def write_settings(env: dict[str, str]) -> list[str]:
            launch.write_settings(settings_file, env)
            return cmd

        prepare["_prepare_argv"] = write_settings

    def secret_values():
        # Read by the spawn once the login is selected, when the settings have been read.
        yield from _mcp_server_secret_values(request.mcp_servers)
        yield from launch.secret_values()

    try:
        # tail_repair recovers a malformed-but-repairable final JSON object instead of dropping it.
        async with contextlib.aclosing(
            ndjson_from_cli(
                cmd,
                cwd=workspace,
                env=child_env,
                stdin_data=stdin_data,
                tail_repair=_claude_tail_repair,
                on_spawn=request.on_spawn,
                engine="claude",
                workload=request.workload,
                secret_fill_skip=request.secret_fill_skip,
                auth_env=claude_code_auth_env(request.env),
                select_login=launch.login,
                secret_values=secret_values(),
                **prepare,
            )
        ) as stream:
            async for obj in stream:
                if isinstance(obj, dict) and obj.get("type") == "result":
                    refusal = obj if obj.get("is_error") else None
                yield obj
    except RuntimeError as exc:
        if refusal is None or isinstance(exc, ProviderError):
            raise
        said = str(refusal.get("result") or "").strip()
        if not said and isinstance(refusal.get("errors"), list):
            # A result with no text of its own names its failure in ``errors``.
            listed = [e.get("message") if isinstance(e, dict) else e for e in refusal["errors"]]
            said = "; ".join(
                dict.fromkeys(e.strip() for e in listed if isinstance(e, str) and e.strip())
            )
        said = said or "an error result with no text"
        status = refusal.get("api_error_status")
        if status is not None:
            said = f"{said} (api_error_status {status})"
        message = f"Claude Code said: {said}; {exc}"
        # The status is the result's own field and decides quota; the text never does beside it.
        raise classify_provider_error(message, status=status) from exc


# --------------------------------------------------------------------------- SSE route
async def stream_cc_cli_events(request: ClaudeCodeRequest):
    if not resolve_claude_cli():
        # Name where we actually looked: installs differ per machine, so a
        # package-manager prescription here invites installing a second copy.
        raise RuntimeError(
            f"Claude CLI binary 'claude' {claude_cli_search_locations()}. "
            "Install the Claude Code CLI or start this process with a PATH "
            "that reaches the existing install."
        )
    async with contextlib.aclosing(_ndjson_from_cli(request)) as stream:
        async for obj in stream:
            yield obj
    yield {"type": "done"}


def _pp_system(sys_obj: dict[str, Any], theme) -> None:
    txt = (
        f"◼️  **Claude Code Session**  \n"
        f"- id: `{sys_obj.get('session_id', '?')}`  \n"
        f"- model: `{sys_obj.get('model', '?')}`  \n"
        f"- tools: {', '.join(sys_obj.get('tools', [])[:8])}"
        + ("…" if len(sys_obj.get("tools", [])) > 8 else "")
    )
    print_readable(txt, border=False, theme=theme)


def _pp_thinking(thought: str, theme) -> None:
    text = f"""
    🧠 Thinking:
    {thought}
    """
    print_readable(text, border=True, theme=theme)


def _pp_assistant_text(text: str, theme) -> None:
    txt = f"""
    > 🗣️ Claude:
    {text}
    """
    print_readable(txt, theme=theme)


def _pp_tool_use(tu: dict[str, Any], theme) -> None:
    preview = shorten(str(tu["input"]).replace("\n", " "), 130)
    body = f"- 🔧 Tool Use — {tu['name']}({tu['id']}) - input: {preview}"
    print_readable(body, border=False, panel=False, theme=theme)


def _pp_tool_result(tr: dict[str, Any], theme) -> None:
    body_preview = shorten(str(tr["content"]).replace("\n", " "), 130)
    status = "ERR" if tr.get("is_error") else "OK"
    body = f"- 📄 Tool Result({tr['tool_use_id']}) - {status}\n\n\tcontent: {body_preview}"
    print_readable(body, border=False, panel=False, theme=theme)


def _pp_final(sess: CLISession, theme) -> None:
    usage = sess.usage or {}
    cost_str = f"${sess.total_cost_usd:.4f}" if sess.total_cost_usd is not None else "N/A"
    txt = (
        f"### ✅ Session complete - {ln.now_utc().isoformat(timespec='seconds')} UTC\n"
        f"**Result:**\n\n{sess.result or ''}\n\n"
        f"- cost: **{cost_str}**  \n"
        f"- turns: **{sess.num_turns}**  \n"
        f"- duration: **{sess.duration_ms} ms** (API {sess.duration_api_ms} ms)  \n"
        f"- tokens in/out: {usage.get('input_tokens', 0)}/{usage.get('output_tokens', 0)}"
    )
    print_readable(txt, theme=theme)


# --------------------------------------------------------------------------- main parser
async def stream_claude_code_cli(  # noqa: C901
    request: ClaudeCodeRequest,
    session: CLISession | None = None,
    *,
    on_system: Callable[[dict[str, Any]], None] | None = None,
    on_thinking: Callable[[str], None] | None = None,
    on_text: Callable[[str], None] | None = None,
    on_tool_use: Callable[[dict[str, Any]], None] | None = None,
    on_tool_result: Callable[[dict[str, Any]], None] | None = None,
    on_final: Callable[[CLISession], None] | None = None,
) -> AsyncIterator[StreamChunk | CLISession]:
    """Consume ND-JSON from the Claude Code CLI, yield StreamChunks and populate a CLISession."""
    if session is None:
        session = CLISession()
    theme = request.cli_display_theme or "light"
    seen_system_ids: set[str] = set()
    # Tracks ids whose partial deltas were already forwarded, so the later
    # complete ``assistant`` envelope can populate session.messages without
    # duplicating content into the StreamChunk stream.
    partial_message_ids: set[str] = set()
    current_partial_message_id: str | None = None
    partial_without_message_id = False
    saw_result = False

    stream = stream_cc_cli_events(request)
    try:
        async for obj in stream:
            typ = obj.get("type", "unknown")

            # ------------------------ SYSTEM -----------------------------------
            if typ == "system":
                session.session_id = obj.get("session_id", session.session_id)
                session.model = obj.get("model", session.model)
                if on_system:
                    await maybe_await(on_system(obj))
                if request.verbose_output:
                    sid = str(obj.get("session_id", ""))
                    if obj.get("model") and sid not in seen_system_ids:
                        seen_system_ids.add(sid)
                        _pp_system(obj, theme)
                sc = StreamChunk(
                    type="system",
                    metadata={
                        "session_id": obj.get("session_id"),
                        "model": obj.get("model"),
                        "tools": obj.get("tools", []),
                    },
                )
                session.chunks.append(sc)
                yield sc

            # ------------------------ PARTIAL ASSISTANT ------------------------
            elif typ == "stream_event":
                event = obj.get("event") or {}
                event_type = event.get("type")

                if event_type == "message_start":
                    message = event.get("message") or {}
                    current_partial_message_id = message.get("id")
                    continue

                if event_type == "message_stop":
                    current_partial_message_id = None
                    continue

                if event_type != "content_block_delta":
                    continue

                delta = event.get("delta") or {}
                delta_type = delta.get("type")
                content: str | None = None
                chunk_type: str | None = None
                callback = None

                if delta_type == "text_delta":
                    content = delta.get("text")
                    chunk_type = "text"
                    callback = on_text
                elif delta_type == "thinking_delta":
                    content = delta.get("thinking")
                    chunk_type = "thinking"
                    callback = on_thinking

                if not content or chunk_type is None:
                    continue

                message_id = current_partial_message_id
                if message_id:
                    partial_message_ids.add(message_id)
                else:
                    partial_without_message_id = True

                if callback:
                    await maybe_await(callback(content))
                sc = StreamChunk(
                    type=chunk_type,
                    content=content,
                    is_delta=True,
                    metadata=obj,
                )
                session.chunks.append(sc)
                yield sc

            # ------------------------ ASSISTANT --------------------------------
            elif typ == "assistant":
                msg = obj["message"]
                session.messages.append(msg)
                msg_id = msg.get("id")
                has_forwarded_partials = bool(
                    (msg_id and msg_id in partial_message_ids)
                    or (not msg_id and partial_without_message_id)
                )

                for blk in msg.get("content", []):
                    btype = blk.get("type")
                    if btype == "thinking":
                        thought = blk.get("thinking", "").strip()
                        session.thinking_log.append(thought)
                        if has_forwarded_partials:
                            continue
                        if on_thinking:
                            await maybe_await(on_thinking(thought))
                        if request.verbose_output:
                            _pp_thinking(thought, theme)
                        sc = StreamChunk(type="thinking", content=thought, metadata=obj)
                        session.chunks.append(sc)
                        yield sc

                    elif btype == "text":
                        text = blk.get("text", "")
                        if has_forwarded_partials:
                            continue
                        if on_text:
                            await maybe_await(on_text(text))
                        if request.verbose_output:
                            _pp_assistant_text(text, theme)
                        sc = StreamChunk(type="text", content=text, metadata=obj)
                        session.chunks.append(sc)
                        yield sc

                    elif btype == "tool_use":
                        tu = {"id": blk["id"], "name": blk["name"], "input": blk["input"]}
                        session.tool_uses.append(tu)
                        if on_tool_use:
                            await maybe_await(on_tool_use(tu))
                        if request.verbose_output:
                            _pp_tool_use(tu, theme)
                        sc = StreamChunk(
                            type="tool_use",
                            tool_name=tu["name"],
                            tool_id=tu["id"],
                            tool_input=tu["input"],
                            metadata=obj,
                        )
                        session.chunks.append(sc)
                        yield sc

                    elif btype == "tool_result":
                        tr = {
                            "tool_use_id": blk["tool_use_id"],
                            "content": blk["content"],
                            "is_error": blk.get("is_error", False),
                        }
                        session.tool_results.append(tr)
                        if on_tool_result:
                            await maybe_await(on_tool_result(tr))
                        if request.verbose_output:
                            _pp_tool_result(tr, theme)
                        sc = StreamChunk(
                            type="tool_result",
                            tool_id=tr["tool_use_id"],
                            tool_output=tr["content"],
                            is_error=tr["is_error"],
                            metadata=obj,
                        )
                        session.chunks.append(sc)
                        yield sc

            # ------------------------ USER (tool_result containers) ------------
            elif typ == "user":
                msg = obj["message"]
                session.messages.append(msg)
                for blk in msg.get("content", []):
                    if blk.get("type") == "tool_result":
                        tr = {
                            "tool_use_id": blk["tool_use_id"],
                            "content": blk["content"],
                            "is_error": blk.get("is_error", False),
                        }
                        session.tool_results.append(tr)
                        if on_tool_result:
                            await maybe_await(on_tool_result(tr))
                        if request.verbose_output:
                            _pp_tool_result(tr, theme)
                        sc = StreamChunk(
                            type="tool_result",
                            tool_id=tr["tool_use_id"],
                            tool_output=tr["content"],
                            is_error=tr["is_error"],
                            metadata=obj,
                        )
                        session.chunks.append(sc)
                        yield sc

            # ------------------------ RATE LIMIT -------------------------------
            elif typ == "rate_limit_event":
                # The account's usage windows as the provider reported them for this
                # session; the newest replaces any earlier one and rides the result.
                info = obj.get("rate_limit_info")
                if isinstance(info, dict):
                    session.rate_limit = {
                        "observed_at": ln.now_utc().isoformat(),
                        "info": info,
                    }

            # ------------------------ RESULT -----------------------------------
            elif typ == "result":
                saw_result = True
                result = obj.get("result")
                session.result = result.strip() if isinstance(result, str) else ""
                if (
                    isinstance(result_session_id := obj.get("session_id"), str)
                    and result_session_id
                ):
                    session.session_id = result_session_id
                if isinstance(session, _BufferedClaudeSession):
                    session.explicit_empty_result = (
                        isinstance(result, str)
                        and not session.result
                        and obj.get("subtype", "success") == "success"
                    )
                session.usage = obj.get("usage", {})
                # modelUsage is whole-agent-tree (includes Task-tool subagent
                # spawns); the flat `usage` above is top-level-loop-only.
                session.model_usage = obj.get("modelUsage") or {}
                session.total_cost_usd = obj.get("total_cost_usd")
                session.num_turns = obj.get("num_turns")
                session.duration_ms = obj.get("duration_ms")
                session.duration_api_ms = obj.get("duration_api_ms")
                session.is_error = obj.get("is_error", False)
                session.error_status = obj.get("api_error_status")
                # An error result names its failure in ``errors``; its ``result``,
                # when it has one, can be the turn's own text, so the errors the
                # event lists are the result whenever any says something.
                errors = obj.get("errors")
                if session.is_error and isinstance(errors, list):
                    said = [e.get("message") if isinstance(e, dict) else e for e in errors]
                    said = [e.strip() for e in said if isinstance(e, str) and e.strip()]
                    if said:
                        session.result = "; ".join(dict.fromkeys(said))

                # Terminal usage/cost/turns/duration — the only channel run.py
                # reads provider-reported usage from.
                result_meta: dict[str, Any] = {}
                if session.usage:
                    result_meta["usage"] = session.usage
                if session.model_usage:
                    result_meta["model_usage"] = session.model_usage
                if session.total_cost_usd is not None:
                    result_meta["total_cost_usd"] = session.total_cost_usd
                if session.num_turns is not None:
                    result_meta["num_turns"] = session.num_turns
                if session.duration_ms is not None:
                    result_meta["duration_ms"] = session.duration_ms
                if session.rate_limit is not None:
                    result_meta["rate_limit"] = session.rate_limit
                if result_meta:
                    rsc = StreamChunk(type="result", metadata=result_meta)
                    session.chunks.append(rsc)
                    yield rsc

            # ------------------------ DONE -------------------------------------
            elif typ == "done":
                break
    finally:
        await stream.aclose()

    if not saw_result:
        session.is_error = True
        session.error_status = None
        session.result = (
            "Claude Code stream ended without a result event "
            "(stream disconnected before completion)"
        )
        if session.session_id:
            session.result += f" for session {session.session_id}"

    if on_final:
        await maybe_await(on_final(session))
    if request.verbose_output and saw_result:
        _pp_final(session, theme)

    yield session


cc_log = log

_CLAUDE_HANDLER_PARAMS = (
    "on_thinking",
    "on_text",
    "on_tool_use",
    "on_tool_result",
    "on_system",
    "on_final",
)


#: The runtime-state key holding the agent profile a launch is for; see
#: ``ClaudeCodeCLIEndpoint.bind_sandbox_launch_profile``.
_LAUNCH_PROFILE_STATE = "sandbox_launch_profile"


@ClaudeCodeConfigs.CLI._declare
class ClaudeCodeCLIEndpoint(AgenticHandlersMixin, AgenticEndpoint):
    transport_arg_keys = _CLAUDE_HANDLER_PARAMS
    _handler_params = _CLAUDE_HANDLER_PARAMS
    _handler_kwarg = "claude_handlers"
    _request_model = ClaudeCodeRequest
    _runtime_state_fields = ("env", "on_spawn", "secret_fill_skip", "scratch_dir", "output_dir")
    # Claude Code streams a "system" event as soon as the CLI session starts,
    # well before the run completes — see stream_cc_cli() above.
    streams_first_output_early = True
    restores_session_id = True
    # --resume <id> continues the session, so a resumed request sends only the new message.
    continues_natively = True
    continuation_fields = ("resume", "continue_conversation")
    # The request field a model name's effort suffix ("sonnet-high") sets; iModel reads it.
    effort_kwarg = "effort"

    @staticmethod
    def clamp_effort(effort: str, model: str) -> str:
        """``effort`` as ``model`` takes it: ultra becomes max, and xhigh becomes high on a
        model without an xhigh tier. iModel applies it to an effort read off a model name."""
        return _clamp_claude_effort(effort, model)

    def __init__(self, config: EndpointConfig = None, **kwargs):
        handlers = kwargs.pop("claude_handlers", None)
        # Before super(), which deep-copies a supplied config: see
        # take_supplied_runtime_state for what that copy does to a bound method.
        supplied = self.take_supplied_runtime_state(config, kwargs)
        super().__init__(config=config, **kwargs)
        self._init_handlers(handlers, supplied=supplied)

    @property
    def claude_handlers(self):
        return self._handlers

    def bind_sandbox_launch_profile(self, profile: str | None) -> None:
        """Name the agent profile this endpoint's launches are for.

        Held as runtime state, so ``iModel.copy`` keeps it and nothing serializes it. It is not
        one of ``_runtime_state_fields``: no configuration or saved branch can supply it.
        """
        self._runtime_state[_LAUNCH_PROFILE_STATE] = profile

    def create_payload(self, request, **kwargs):
        payload, headers = super().create_payload(request, **kwargs)
        # Set from the bound runtime state alone, over any value the configuration or the call
        # carried, so only the launcher decides which profile's exemption a stored policy gets.
        bound_request = payload["request"]
        bound_request.sandbox_launch_profile = self._runtime_state.get(_LAUNCH_PROFILE_STATE)
        return payload, headers

    @claude_handlers.setter
    def claude_handlers(self, value: dict):
        self._set_handlers(value)

    async def stream(self, request, **kwargs) -> AsyncIterator[StreamChunk]:
        handlers = self._runtime_handlers(kwargs)
        if isinstance(request, dict) and "request" in request:
            request_obj = request["request"]
        else:
            payload, _ = self.create_payload(request, **kwargs)
            request_obj = payload["request"]
        async with contextlib.aclosing(stream_claude_code_cli(request_obj, **handlers)) as gen:
            async for item in gen:
                if isinstance(item, CLISession):
                    # Turns the session's terminal verdict into a chunk — see
                    # docs/internals/providers.md#a-session-terminal-error-must-be-turned-back-into-a-stream-chunk.
                    if item.is_error and not any(c.type == "error" for c in item.chunks):
                        yield StreamChunk(
                            type="error",
                            content=item.result or "Claude Code session failed",
                            is_error=True,
                            # the run classifies by this, ahead of the text (classify_provider_error)
                            metadata=(
                                {"error_status": item.error_status}
                                if item.error_status is not None
                                else {}
                            ),
                        )
                    continue
                yield item

    async def _call(
        self,
        payload: dict,
        headers: dict,  # type: ignore[unused-argument]
        **kwargs,
    ):
        request: ClaudeCodeRequest = payload["request"]
        session = _BufferedClaudeSession()
        handlers = self._runtime_handlers(kwargs)

        for leg in range(2):
            async with contextlib.aclosing(
                stream_claude_code_cli(request, session, **handlers)
            ) as gen:
                async for _ in gen:
                    pass  # The parser accumulates each leg in the shared session.
            if (
                leg
                or not request.auto_finish
                or request.no_session_persistence
                or session.is_error
                or not session.explicit_empty_result
                or not session.session_id
            ):
                break
            # Preserve the caller's live runtime state, including the bound supervisor
            # callback and its receiver, while copying the rest of the request.
            runtime_state = (getattr(request, name) for name in self._runtime_state_fields)
            request = deepcopy(request, {id(value): value for value in runtime_state})
            request.prompt = "Please provide the final result message only"
            request.max_turns = 1
            request.resume = session.session_id
            request.session_id = None
            request.continue_conversation = False
            request.fork_session = False
        cc_log.info(f"Session {session.session_id} finished with {len(session.chunks)} chunks")
        if session.is_error:
            # Classified on the result event's own text: the assistant text joined
            # below can name a different failure than the one that ended the run.
            if session.session_id:
                self.session_id = session.session_id
            failure = classify_provider_error(
                session.result or "Claude Code session failed",
                status=session.error_status,
            )
            failure.provider_session_id = session.session_id or None
            raise failure
        texts = []
        for sc in session.chunks:
            if sc.type == "text" and sc.content is not None:
                texts.append(sc.content)

        if session.result and (not texts or session.result.strip() != texts[-1].strip()):
            texts.append(session.result)

        session.result = "\n".join(texts)
        # Unconditional: the bounded activity record carries no tool inputs,
        # so it needs no redaction and costs a few keys. The full summary,
        # which does carry inputs, stays opt-in.
        session.populate_activity()
        if request.cli_include_summary:
            session.populate_summary()

        return to_dict(session, recursive=True)
