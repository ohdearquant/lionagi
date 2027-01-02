"""Codex CLI as a chat-completion backend (lion1 ADR-0009): `codex exec`, one call per turn.

The view goes in as one prompt with its roles marked, the model's final message comes out. The
CLI is an agent, so every feature that lets the model act is switched off by flag (shell, exec,
web search, sub-agents, images, apps, browser, computer use, plugins, hooks, goals). Every command
the model wants goes through this runtime's handlers as LNDL. Without those flags a read-only
sandbox still let the model read this machine and search the web for the upstream fix: 34 commands
and 850k input tokens in one turn. Usage comes from the `turn.completed` event, whose input count
is handed back as the prompt count; there is no cost on a subscription, so `total_cost_usd` stays
None and the bench records the spend as unknown, never as zero.

The flags are not the whole of it. The CLI's model catalogue gives each model a tool mode and a
sub-agent version, and for a model whose entry names them no flag removes those tools: measured on
0.156.1 with gpt-6-luna, every flag here left the model a code-execution tool and six sub-agent
tools, and it started a sub-agent when asked; the stream showed neither call. So each call hands
the CLI a catalogue of its own making: every entry of the CLI's (`codex debug models`, its answer
kept) rebuilt from the fields a chat needs (`KEPT`) with its shell type disabled and no tool
listed (`CHAT`). A field a later release adds is not carried over; the CLI's parser takes an
unknown field without complaint, so the filter is here. With that and the flags the model lists
no tool and can run no command, search or spawn, and the prompt of a one-line question fell from
4,795 input tokens to 191.

What a release gives its model by another route would show in no event. So before the first prompt on a
release the CLI is started as a call of `Codex` starts it, with one tool of a turn's server and its provider's
address set to a server of the backend's own (`_stand_in`), and the request it sends there is read: the
release is refused when that offers any tool but the one and the CLI's three resource functions (ADR-0157
D11). No model is asked and nothing is spent. What the check found is kept a day for every process of this
user (`_kept`).

The CLI's own base instructions describe an agent with a shell in a read-only workspace; with the
tools off, a reasoning model reads that as a broken interface and, one reply in three at turn one,
answers "unable to access repository tools" instead of writing LNDL. `model_instructions_file`
replaces those instructions with a chat framing and `include_environment_context=false` drops the
cwd and sandbox lines; measured on gpt-5.6-luna, the turn-one prompt falls from 7.4k to 3.6k tokens
and the refusals stop (0 of 12 turn-one samples; 4 of 12 before). The shared `~/.codex` home
injects its own AGENTS.md and every plugin's skill list into the prompt, so a call runs from a
private home when one is given (`home`): a directory holding only `auth.json` as a symlink to the
real one. The login crate writes that file in place (`OpenOptions` truncate+write, no rename), so
the link stays a link and both homes read one file. `CODEX_ACCESS_TOKEN` alone is refused (401), so
the link is the way. A scratch AGENTS.md beside the call says there are no guidance files to read,
for the shared-home case.

A turn the stream says failed, or a child that exits non-zero, is a failed attempt whatever text
it left. A failed call is retried when the stream says the failure was the transport's or the model
returned nothing: `turn.failed` on a 429/5xx or a timeout (never on 401/403), or `turn.completed`
with no message (a reasoning-heavy turn that ran out of output). Each call has its own scratch
directory, reused by its retries and removed once its child is joined; a call that fails for good
lands on `calls` as a failed envelope carrying its attempts' usage and the last attempt's raw
stream and stderr, since the scratch is gone: each text, the error's too, by its head and tail
within `claude_code._DIAGNOSTIC_CHARS` characters, counting what it left out. The notes of any call
(its events of note, each failed attempt's reason) are kept to the first `_NOTES`, each of them by
its head and tail within the same cap, then one entry counting the rest.

`CodexSession` is the same CLI kept on one thread per run (lion1 ADR-0009/C7): the first call starts a
thread, each later call resumes it (`codex exec resume <thread>`) with only what the view gained,
and the run's system prompt is the CLI's instructions. Measured on 0.156.1: a resumed thread
remembers its turns and takes the same flags and catalogue; resumed from another directory it is
sent that directory's AGENTS.md again, so every child runs in one; the instructions are read again
at every resume; the stream's `turn.completed` then carries the THREAD's running totals (456 after
177 and 279), so a call's share is read against the totals of the call before. The CLI's `exec`
has no fork, so a thread is gone on in place.

Built with an `actor`, a `CodexSession` acts (lionagi ADR-0157 D6): each attempt opens a `ToolServer`
for the run and turn it serves and names it to the CLI as `mcp_servers.<server>` on the command line,
with the path of the file holding the turn's secret, never the secret, and with its tools approved:
`codex exec` refuses every call to a server whose tools are not, having nobody to ask (measured on
0.177.1). Every other way for the model to act stays off as above, but one no flag removes: with
any server named, the CLI offers its model three tools of its own that read a server's resources
(`list_mcp_resources`, `list_mcp_resource_templates`, `read_mcp_resource`). Measured on 0.177.1, the
model called all three, and each reached only the turn's server, which has no resources and declined
it, so nothing ran. The run's handlers are the only tools that do anything, and each call lands on
the run's record through `Actor.call`. A call to one of the turn's tools that the CLI refused before
it reached the server, or a connection the server refused, fails the call; a resource request the
server declined does not. An attempt whose model called a tool is never retried: its handlers have
run, and a second attempt would answer without knowing.

The flags name the turn's server and do not make it the only one: `--ignore-user-config` leaves out the
user's file, and the CLI still reads the machine's, a managed and a trusted project's configuration,
each of which can name servers of its own (read in the 0.177.1 source). So before each attempt the CLI
is asked for its servers (`codex mcp list`) under the attempt's settings, and an attempt that would
have any but the turn's, or whose list cannot be read, fails the call with no prompt sent (`_others`).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import tempfile
import time
import weakref
from asyncio import CancelledError
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from lionagi.backends import _kept
from lionagi.backends._stand_in import StandIn
from lionagi.backends._transport import _retries
from lionagi.backends.claude_code import (
    _CHECK_S,
    _CHECK_SERVER,
    _ENV_KEPT,
    _REPLY,
    ClaudeCodeError,
    _beyond,
    _check_server,
    _child_env,
    _clipped,
    _identity,
    _named,
    _new,
    _plain,
    _Point,
    _prefix,
    _prompt,
    _refuse_images,
    _Step,
    _transcript,
)
from lionagi.backends.mcp_server import ToolServer, ToolServerError
from lionagi.ln import _child
from lionagi.runtime.actor import Actor, Message, Reply, SessionPlan
from lionagi.version import __version__

__all__ = (
    "TRANSIENT",
    "DISABLED",
    "KEPT",
    "CHAT",
    "INSTRUCTIONS",
    "SCRATCH_AGENTS_MD",
    "CodexError",
    "Codex",
    "CodexSession",
)

TRANSIENT = ("429", "500", "502", "503", "504", "timed out", "timeout", "overloaded")
# never retried, whatever else the message says ("401 Unauthorized: request timeout" is an auth failure)
AUTH = re.compile(r"\b40[13]\b|unauthori[sz]ed|forbidden", re.IGNORECASE)
_UNSTARTED = "could not be started"  # how a failure to start the CLI begins
DISABLED = (  # codex features that let the model act; `codex features list` names them
    "plugins",  # the plugin catalog and their skills would ride into every prompt
    "hooks",
    "shell_tool",
    "unified_exec",
    "skill_search",
    "tool_suggest",
    "sleep_tool",
    "apps",
    "browser_use",
    "browser_use_external",
    "computer_use",
    "multi_agent",  # spawn_agent worked with only the shell off
    "image_generation",
    "view_image",
    "goals",  # get_goal, create_goal, update_goal
)
# the functions the CLI offers its model whenever a server is named, which no flag removes. They read a
# server's resources, and the turn's server has none (measured on 0.177.1)
_RESOURCES = {"list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"}
# what a chat needs of the CLI's catalogue entry for a model: its name, its window, how it reasons,
# how its request is shaped. Nothing else of an entry is handed back, so a field that gives a model
# a tool (its tool mode, its sub-agent version, its patch and search tools, any a later release adds)
# is never among them
KEPT = (
    "slug",
    "display_name",
    "visibility",
    "supported_in_api",
    "priority",
    "supported_reasoning_levels",
    "default_reasoning_level",
    "default_reasoning_summary",
    "support_verbosity",
    "default_verbosity",
    "context_window",
    "max_context_window",
    "effective_context_window_percent",
    "truncation_policy",
    "use_responses_lite",
)
_CATALOG_S = 60.0  # how long the CLI has to print its catalogue: it reads a file, 0.13 s measured
# a restart's price, a character sent outside the provider's cache in reads of one inside it: the
# provider's published prices put cached input at a tenth of fresh input and charge nothing more
# to write. A subscription bills neither; the ratio only weighs a restart. Assumed, not measured
# (lion1 ADR-0009/A4)
_FRESH_OVER_CACHED = 10
# the provider's cache life from its last read: 5 to 10 minutes idle by its documentation, the low
# end taken (lion1 ADR-0009/A4)
_CACHE_TTL_S = 300.0
_TAIL = 65536  # the most of a thread's session file read for its last token count
_THREAD = re.compile(
    r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
)  # a thread id as the CLI prints it
_SERVER = re.compile(r"[A-Za-z0-9_-]+")  # a server name the CLI's dotted configuration key can hold
_clock = time.monotonic
INSTRUCTIONS = (  # replaces the CLI's base instructions, which describe an agent with tools
    "You are a language model completing a conversation. The conversation arrives as tagged blocks "
    "(USER, ASSISTANT, SYSTEM); the latest messages define the format your reply must take. Reply "
    "only in that format, with nothing before or after it.\n"
)
# what every entry says beside `KEPT`: fields the CLI's parser requires, as they stand for a chat
CHAT = {
    "shell_type": "disabled",
    "experimental_supported_tools": [],
    "base_instructions": INSTRUCTIONS,
}
SCRATCH_AGENTS_MD = (  # beside the shared home's AGENTS.md, which says to read guidance files first
    "This process is a text harness. Reply only in the format the latest user message specifies; "
    "there are no guidance files to read.\n"
)
_NOTES = 20  # the most notes a call's envelope keeps
_LIST = (
    "mcp",
    "list",
    "--json",
)  # the CLI's servers, each with whether it is on and how it is reached


class CodexError(RuntimeError):
    pass


@dataclass(frozen=True)
class _Program:
    """The CLI as it was last checked, and what each call takes from that."""

    file: str  # the CLI's file, links followed: the one that answered, and the one a call starts
    catalog: str  # the catalogue a call hands it
    seen: tuple = ()  # what the answers stand for (`Codex._program`)
    until: float = 0.0  # until when they hold, by `time.time`


@dataclass
class Codex:
    model: str | None = None  # None: the CLI's default
    effort: str | None = None  # model_reasoning_effort: low | medium | high | xhigh | max
    cli: str | None = None
    # CODEX_HOME for the call; None = the CLI's own (shared) home, `.codex` in the child's HOME
    home: str | None = None
    # the child's whole environment: the host's to set to its own login and nothing else (ADR-0142).
    # None: this process's home, user, path, shell, temporary directory, locale and time zone and
    # nothing more (lionagi ADR-0157 D6): a provider key reaches the child only in an `env` given.
    # `home`, when given, is set in it
    env: dict[str, str] | None = None
    timeout: float = 900.0  # per attempt; a high-effort model on a large view takes minutes
    retries: int = 2  # further attempts after a transient failure or an empty answer
    calls: list[dict] = field(
        default_factory=list
    )  # per call: usage, timing, model, events of note
    _checked: _Program | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        _retries(self.retries)
        self.cli = self.cli or shutil.which("codex")
        if not self.cli:
            raise CodexError("codex CLI not found on PATH")
        if self.home is not None:
            self.home = os.path.expanduser(self.home)
            if not os.path.exists(os.path.join(self.home, "auth.json")):
                raise CodexError(
                    f"{self.home} has no auth.json; make it a symlink to the real one: "
                    f"mkdir -p {self.home} && ln -s ~/.codex/auth.json {self.home}/auth.json"
                )

    def argv(self, file: str, scratch: Path, served: list[str] | None = None) -> list[str]:
        return [
            file,
            "exec",
            "--json",
            "--ephemeral",
            "--ignore-user-config",  # config.toml only; AGENTS.md and plugins need `home`
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "-C",
            str(scratch),
            *self._flags(scratch, served),
        ]

    def _flags(self, scratch: Path, served: list[str] | None = None) -> list[str]:
        """What every call passes, one-shot or on a thread: nothing that acts, the framing, the model,
        and the turn's server when one is `served`. Each `-c` value is a TOML literal; a JSON string
        is one."""
        argv = [
            "-c",
            f"model_catalog_json={json.dumps(str(scratch / 'models.json'))}",  # `CHAT` in every entry
            "-c",
            "agents.max_depth=0",  # removes the first sub-agent version's spawn_agent; the flag does not
            "-c",
            'web_search="disabled"',
            "-c",
            "tools.web_search=false",
            "-c",
            f"model_instructions_file={json.dumps(str(scratch / 'instructions.md'))}",
            "-c",
            "include_environment_context=false",  # the cwd and sandbox lines: a workspace it refuses to edit
            "-c",
            "include_permissions_instructions=false",
            "-c",
            "include_apps_instructions=false",
            "-c",
            "include_collaboration_mode_instructions=false",
            "-c",
            "skills.bundled.enabled=false",  # the CLI's own skills, listed in every prompt (2.5k characters)
            "-c",
            "tools.experimental_request_user_input.enabled=false",  # nobody is there to answer
            "-o",
            str(scratch / "last.txt"),
        ]
        for feature in DISABLED:
            argv += ["--disable", feature]
        if self.model:
            argv += ["-m", self.model]
        if self.effort:
            argv += ["-c", f"model_reasoning_effort={json.dumps(self.effort)}"]
        argv += [*(served or ()), "-"]  # the prompt on stdin
        return argv

    async def __call__(self, messages: list[Message]) -> str:
        _refuse_images(messages, CodexError)
        prompt = _transcript(messages).encode()
        usage_total: Counter = Counter()
        notes: list[str] = []
        t0 = time.monotonic()
        error: str | None = None
        try:
            program = await self._program()
        except (
            CodexError
        ) as e:  # no attempt went out; the call still lands its envelope (lion1 ADR-0009/C5)
            self.calls.append(
                {**self._envelope(usage_total, notes, t0, 0), "error": _clipped(str(e))}
            )
            raise
        # this call's own directory: its retries reuse it, and it goes once the child is joined
        scratch = Path(tempfile.mkdtemp(prefix="lionagi-codex-"))
        sent = 0  # attempts that were started
        answered = 0  # attempts that came back, billed whether or not they answered
        unknown = False  # an attempt's totals were missing, in part or whole: `_share`
        text, raw, usage = None, {}, {}
        try:
            (scratch / "AGENTS.md").write_text(SCRATCH_AGENTS_MD)
            (scratch / "instructions.md").write_text(INSTRUCTIONS)
            (scratch / "models.json").write_text(program.catalog)
            argv = self.argv(program.file, scratch)
            for attempt in range(self.retries + 1):
                error = await self._others(argv, scratch)
                if error is not None:
                    break
                sent += 1
                text, totals, failure, seen, raw, _ = await self._attempt(prompt, scratch, argv)
                answered += 1
                usage, lost = _share(totals, None)
                usage_total.update(usage)
                notes += seen
                unknown = unknown or lost
                if text is not None:
                    break
                notes.append(f"attempt {attempt + 1} failed: {failure}")
                if attempt < self.retries and _transient(failure):
                    await asyncio.sleep(2.0 * 2**attempt)
                    continue
                error = f"codex {failure}"
                break
        except BaseException as e:
            # a cancel in a backoff, or anything raised in a later attempt, after an attempt came back:
            # that attempt's usage still lands on `calls` (lion1 ADR-0009/C5)
            if answered:
                envelope = {
                    **self._envelope(usage_total, notes, t0, sent),
                    "error": _cause(e),
                }
                if unknown or sent > answered:  # the attempt it ended in was never read
                    envelope["usage_unknown"] = True
                self.calls.append(envelope)
            raise
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        envelope = self._envelope(usage_total, notes, t0, sent)
        if unknown:
            envelope["usage_unknown"] = True
        if error is not None:
            # the billed attempts' usage and the last attempt's raw stream ride on the failed envelope
            # (lion1 ADR-0009/C5): the scratch that held the stream is gone. Each text is kept by head and tail
            self.calls.append(
                {**envelope, "error": _clipped(error), **{k: _clipped(v) for k, v in raw.items()}}
            )
            raise CodexError(error)
        self.calls.append(envelope)
        # the answering attempt's input count, cache read included, is the prompt it sent (lion1 ADR-0009/C2);
        # the envelope sums every attempt for the bill
        return Reply(text, prompt_tokens=usage.get("input_tokens"))

    def _envelope(self, usage_total: Counter, notes: list[str], t0: float, attempts: int) -> dict:
        cached = usage_total.get("cached_input_tokens", 0)
        kept = [_clipped(n) for n in notes[:_NOTES]]
        if len(notes) > _NOTES:
            kept.append(f"[{len(notes) - _NOTES} more note(s) omitted]")
        return {
            "model": self.model,
            "effort": self.effort,
            "duration_api_ms": int((time.monotonic() - t0) * 1000),
            "attempts": attempts,
            "total_cost_usd": None,  # a subscription, not a meter
            "usage": {
                **usage_total,
                "input_tokens": usage_total.get("input_tokens", 0) - cached,
                "cache_read_input_tokens": cached,
                "cache_creation_input_tokens": usage_total.get("cache_write_input_tokens", 0),
                "output_tokens": usage_total.get("output_tokens", 0),
            },
            "notes": kept,
        }

    def _env(self) -> dict[str, str]:
        """The child's whole environment: `env`, else the kept names of this process's (lionagi
        ADR-0157 D6), with `home` as its CODEX_HOME."""
        env = _child_env(self.env)
        if self.home:
            env["CODEX_HOME"] = self.home
        return env

    async def _program(self) -> _Program:
        """The CLI's file and the catalogue a call hands it: every entry of the CLI's own rebuilt from
        `KEPT` and `CHAT`. Asked of the CLI, after its release, which is then checked with it
        (`_accepted`). All of it is kept for a day while the CLI's file is the one that answered: a file
        put in its place, as an upgrade under a live backend puts one, is asked again (calls that start
        together before one has its answer each ask). A call starts the file it got here in every attempt,
        so a file whose check has not passed is started by no call under way. A CLI that is refused,
        or prints no release or no catalogue, or exits non-zero whatever it printed, fails the call, and
        so does a `model` its catalogue does not list. Either way no prompt has gone out."""
        try:
            file, stamp = _identity(self.cli)
        except ClaudeCodeError as e:
            raise CodexError(str(e)) from None
        seen = (file, stamp, self.model, self.effort, self._env())
        held = self._checked
        if held is None or seen != held.seen or time.time() >= held.until:
            code, out, err = await self._ask(file, "--version")
            release = re.search(r"\d+\.\d+\.\d+[^\s]*", out) if code == 0 else None
            if release is None:
                raise CodexError(
                    f"a CLI that printed no release ({_clipped(out + err)!r}) is not started: {file}"
                )
            code, out, err = await self._ask(file, "debug", "models")
            try:
                if code != 0:
                    raise ValueError("the command failed")
                models = json.loads(out)["models"]
                if not all(isinstance(entry, dict) for entry in models):
                    raise TypeError("an entry that is no object")
                entries = [
                    {**{k: entry[k] for k in KEPT if k in entry}, **CHAT} for entry in models
                ]
            except (ValueError, KeyError, TypeError, RecursionError):
                raise CodexError(
                    f"codex debug models printed no model catalogue (exit {code}): "
                    f"{_clipped(err.strip() or out.strip())}"
                ) from None
            slugs = {entry["slug"] for entry in entries if isinstance(entry.get("slug"), str)}
            if self.model is not None and self.model not in slugs:
                raise CodexError(
                    f"model {self.model!r} is not in the CLI's model catalogue "
                    f"({', '.join(sorted(slugs)) or 'no model'})"
                )
            catalog = json.dumps({"models": entries})
            until = await self._accepted(file, stamp, release.group(), catalog)
            self._checked = held = _Program(file, catalog, seen, until)
        return held

    async def _accepted(
        self, file: str, stamp: tuple[int, ...], release: str, catalog: str
    ) -> float:
        """Until when the CLI may be started, by `time.time`: what a check of it leaves (`_kept.once`). A
        release that is refused or could not be checked is an error."""
        depends = {
            "program": [file, *stamp],
            "release": release,
            "lionagi": __version__,
            "args": self.argv(file, Path()),
            "catalog": catalog,
            "env": {k: v for k, v in self._env().items() if k == "HOME" or k not in _ENV_KEPT},
        }
        try:
            until, refused = await _kept.once(
                "codex",
                depends,
                lambda folder: self._offers(file, release, catalog),
                wait=2 * _CHECK_S,
            )
        except (_kept.NotKeptError, OSError, ToolServerError) as e:
            raise CodexError(f"codex-cli {release} could not be checked: {e}") from None
        if refused is not None:
            raise CodexError(refused)
        return until

    async def _offers(self, file: str, release: str, catalog: str) -> str | None:
        """Why a release is refused, or None: whether the request the CLI sends its model offers the turn's
        tool and nothing else. It is started as an attempt of `Codex` is, with a server that offers one tool, but for
        the address of its provider, which is a `StandIn`. That address ends as the provider's own does:
        the CLI goes by the end when it tells whether it talks to its own provider. A request in any
        other form than plain JSON is not read, so the CLI is told not to compress it.

        Any program on this machine can post to the stand-in, so the prompt holds a word made for this
        check, which the CLI is given on its stdin and in no argument. Only a request with the word
        shows that the turn's tool was offered; one without it can still get the release refused."""
        word = secrets.token_hex(16)
        scratch = Path(tempfile.mkdtemp(prefix="lionagi-codex-"))
        try:
            (scratch / "AGENTS.md").write_text(SCRATCH_AGENTS_MD)
            (scratch / "instructions.md").write_text(INSTRUCTIONS)
            (scratch / "models.json").write_text(catalog)
            async with _check_server() as server, StandIn() as asked:
                address = json.dumps(f"{asked.url}/backend-api/codex")
                told = ["-c", f"openai_base_url={address}"]
                told += ["-c", "features.enable_request_compression=false"]
                argv = self.argv(file, scratch, [*_served(server), *told])
                # no proxy is handed the login, which goes to the stand-in unencrypted
                env = {**self._env(), "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
                error = await self._others(argv, scratch, server=server, env=env)
                if error is not None:
                    raise CodexError(error)
                proc = await _child.start(*argv, stdin=True, cwd=scratch, env=env)
                try:
                    out, err = await proc.communicate(f"Reply with OK. {word}\n".encode(), _CHECK_S)
                    said = f"exited {proc.returncode}: {(out + err).decode(errors='replace')}"
                except TimeoutError:
                    said = f"nothing within {_CHECK_S:.0f}s"
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        own = [body for body in asked.requests if word in json.dumps(body)]
        if not own and not asked.unread:
            raise CodexError(
                f"codex-cli {release} could not be checked: it sent its model no request: {_clipped(said)}"
            )
        offered = {name for body in asked.requests for name in _offered(body)}
        mine = {f"mcp__{_CHECK_SERVER}{sep}release_check" for sep in (".", "__")}
        if asked.unread:
            why = "sent a request that cannot be read, so what it offers is not known"
        elif more := sorted(offered - mine - _RESOURCES):
            why = f"offers its model tools the turn did not: {_clipped(', '.join(more))}"
        elif mine.isdisjoint(name for body in own for name in _offered(body)):
            why = "did not offer its model the turn's tool"
        else:
            return None
        return f"codex-cli {release} is not started: checked with its own tools off, it {why}"

    async def _others(
        self,
        argv: list[str],
        scratch: Path,
        cwd: Path | None = None,
        server: ToolServer | None = None,
        env: dict[str, str] | None = None,
    ) -> str | None:
        """Why the turn `argv` starts may not go out: the CLI's own list of its servers names one beside
        the turn's `server`, does not hold that one as it was handed over, or cannot be read. None when
        the turn's server is the only one, or there is none and the turn was handed none.

        The CLI lists them in the turn's directory under the turn's settings and environment (`env`, or
        every attempt's). Its list command has no
        `--ignore-user-config`, so it is asked from a home of its own that holds the login and no
        configuration, as `exec` with that flag reads the real one; the login stays, since a managed
        configuration is fetched with it. It passes over `--disable`, so each feature goes by its
        configuration key. The list prints each server's environment as it stands, secrets with it,
        so nothing of it but the servers' names is ever repeated."""
        cwd, env = cwd or scratch, dict(env or self._env())
        home = Path(tempfile.mkdtemp(prefix="home-", dir=scratch))
        login = cwd / _codex_home(env) / "auth.json"
        if login.exists():
            (home / "auth.json").symlink_to(login)
        env["CODEX_HOME"] = str(home)
        settings: list[str] = []
        for flag, value in zip(argv, argv[1:], strict=False):
            if flag == "-c":
                settings += ["-c", value]
            elif flag == "--disable":
                settings += ["-c", f"features.{value}=false"]
        try:
            code, out, err = await self._ask(argv[0], *_LIST, settings=settings, cwd=cwd, env=env)
            if code != 0:
                raise ValueError(f"exit {code}: {_clipped(err.strip())}")
            on = {}
            for entry in json.loads(out):
                name, enabled, transport = entry["name"], entry["enabled"], entry["transport"]
                if not (
                    isinstance(name, str)
                    and isinstance(enabled, bool)
                    and isinstance(transport, dict)
                ):
                    raise TypeError("an entry of another shape")
                if enabled:
                    on[name] = transport
        except (CodexError, ValueError, KeyError, TypeError, RecursionError) as e:
            return (
                "codex's list of its MCP servers could not be read, so nothing was sent: "
                f"{type(e).__name__}: {e}"
            )
        if server is not None:
            handed, own = server.bridge(secret_file=True), on.pop(server.name, None)
            if own is None or any(own.get(k) != handed[k] for k in ("command", "args", "env")):
                return (
                    f"codex does not list the turn's server {server.name!r} as it was handed over, so "
                    "nothing was sent: another configuration on this machine sets or disables it"
                )
        if on:
            return (
                f"codex would also give the model the MCP server(s) {', '.join(map(repr, sorted(on)))}, "
                "so nothing was sent: the only tools it may have are the turn's. The user's own "
                "configuration is not read, so the machine's, a managed or a trusted project's names "
                "them (codex does not say which); take them out of it or disable them there"
            )
        return None

    async def _ask(
        self,
        file: str,
        *args: str,
        settings: list[str] | None = None,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[int | None, str, str]:
        """`codex <args>`, after `settings`, with nothing on its stdin, within `_CATALOG_S`: its exit
        code and what it printed. An error names `args` alone."""
        try:
            proc = await _child.start(
                file,
                *(settings or ()),
                *args,
                cwd=cwd,
                env=self._env() if env is None else env,
            )
        except OSError as e:
            raise CodexError(f"codex {' '.join(args)} could not be started: {e}") from None
        try:
            out, err = await proc.communicate(None, _CATALOG_S)
        except TimeoutError:
            raise CodexError(
                f"codex {' '.join(args)} did not answer within {_CATALOG_S:.0f}s"
            ) from None
        return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")

    async def _attempt(
        self, prompt: bytes, scratch: Path, argv: list[str], cwd: Path | None = None
    ) -> tuple[str | None, dict, str, list[str], dict, str | None]:
        """One `codex exec` in `scratch`, or in `cwd` with its files in `scratch`: (text or None,
        usage, why None, notes, the raw stream and stderr when the child answered, the thread the
        stream named)."""
        last = scratch / "last.txt"
        last.unlink(missing_ok=True)
        try:
            proc = await _child.start(*argv, stdin=True, cwd=cwd or scratch, env=self._env())
        except OSError as e:  # nothing went out
            return None, {}, f"{_UNSTARTED}: {e}", [], {}, None
        try:
            out, err = await proc.communicate(prompt, self.timeout)
        except TimeoutError:
            return None, {}, f"timed out after {self.timeout:.0f}s", [], {}, None
        raw = {"stream": out.decode(errors="replace"), "stderr": err.decode(errors="replace")}
        usage: dict = {}
        notes: list[str] = []
        failures: list[str] = []
        kinds: Counter = Counter()
        text_from_events: str | None = None  # the last non-empty message; the final one can be ""
        thread: str | None = None
        failed: str | None = None  # the turn's own failure, as its `turn.failed` said it
        for line in raw["stream"].split("\n"):  # an event ends at LF; its text may hold U+2028
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):  # not JSON, or nested past the parser's depth
                continue
            if not isinstance(event, dict):  # JSON, and no event
                continue
            kind = event.get("type")
            if not isinstance(kind, str):  # no event the stream carries
                continue
            item = event.get("item") if isinstance(event.get("item"), dict) else {}
            kinds[f"{kind}/{item['type']}" if item.get("type") else kind] += 1
            if kind == "thread.started":
                thread = (
                    event.get("thread_id") if isinstance(event.get("thread_id"), str) else thread
                )
            elif kind == "turn.completed":
                usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
            elif kind == "turn.failed":
                error = event.get("error")
                failed = str(error.get("message") if isinstance(error, dict) else error)[:300]
                failures.append(failed)
            elif kind == "error":
                failures.append(str(event.get("message"))[:300])
            elif item.get("type") == "agent_message":
                said = item.get("text")  # a text, or nothing to take
                text_from_events = said if isinstance(said, str) and said else text_from_events
            elif item.get("type") == "error":
                notes.append(str(item.get("message"))[:300])
            elif item.get("type") in (
                "command_execution",
                "file_change",
                "mcp_tool_call",
                "web_search",
                "collab_tool_call",
            ):  # none with DISABLED and CHAT in force. The stream is no proof of that: it showed
                # nothing of a sub-agent the model started, nor of its code-execution call (0.156.1)
                # an item is named as it starts and again as it completes, so each note says which
                phase = kind.removeprefix("item.")
                what = (
                    f"{item.get('server')}.{item.get('tool')}"  # the server's tool, as it was called
                    if item["type"] == "mcp_tool_call"
                    else str(item.get("command") or item.get("tool") or item)
                )
                notes.append(f"{item['type']} {phase}: {what[:120]}")
        stderr_tail = err.decode(errors="replace").strip()[-300:]
        if failed is not None or proc.returncode != 0:
            # the turn's verdict, whatever text it left: a turn that failed is no answer, and its
            # own failure names it (reconnects precede it)
            head = f"exited {proc.returncode}: " if proc.returncode != 0 else "turn failed: "
            why = head + (failed or (failures[-1] if failures else stderr_tail))
            return None, usage, why, notes + failures, raw, thread
        text = last.read_text(errors="replace") if last.exists() else ""
        if not text.strip():
            text = text_from_events or ""
        if text.strip():  # reconnects on a call that still answered are its notes
            return text, usage, "", notes + failures, raw, thread
        if failures:  # reconnects, and no turn that answered or failed
            why = f"exited {proc.returncode}: " + failures[-1]
        else:
            why = f"no message: events {dict(kinds)}; " + ("; ".join(notes) or stderr_tail)
        return None, usage, why, notes + failures, raw, thread


@dataclass
class CodexSession(Codex):
    """The chat-completion shape on one CLI thread per run: the first call starts a thread, each
    later call resumes it with only what the view gained since, and the CLI keeps the conversation.
    The run's system prompt is the CLI's instructions, written again for every call (the CLI reads
    them at each resume). Without an `actor` the model has no tools, as in `Codex`; with one, the
    run's handlers are its tools (the module's note).

    The CLI's `exec` cannot fork a thread, so a call goes on in place and the thread holds every
    prompt it was sent. When the view changes under what the thread holds (a context.hide,
    context.show or context.summarize, or the runtime's fold event), the session either goes on,
    holding what the view no longer shows, or starts a new thread from the whole view. It starts
    over only when that pays: what it frees, read on each of the next `payback` turns, must cost at
    least what it sends again outside the cache (`_FRESH_OVER_CACHED` reads a character; a thread
    idle past `_CACHE_TTL_S` is priced as sent again either way). The fold always starts it over.

    An attempt that fails on a resumed thread leaves that thread in a state this backend cannot
    see (the CLI may have kept the prompt): its retry starts a new thread from the whole view, and
    a call that fails or is cancelled there is never gone on from.

    The CLI writes each thread's session file, every prompt and reply of it, under its home: the
    shared one unless `home` is given. This backend reads that file for its meter and its prompt
    count and removes none of them."""

    # with `actor` the session acts: the handlers the actor's profile offers the run it serves are its
    # tools, through a `ToolServer` opened for each attempt's run and turn and handed to the CLI as
    # `mcp_servers.<server>`. Without, the chat shape: the model answers in text
    actor: Actor | None = None
    server: str = "lionagi"
    # the turns a restart the view asks for must repay itself in (`_step`)
    payback: int = 10
    # a prompt count and the characters it stood in, from a session before this backend's (a resumed
    # chat's last call): the first start's figure stands on it; each start after sets its own
    base: tuple[int, int] | None = None
    session_id: str | None = None  # the current thread, as the CLI named it
    sent: dict[str, int] = field(default_factory=dict)  # entry name -> hash of what the thread got
    restarts: int = 0  # threads started over because the view changed under them
    _last: dict | None = field(default=None, repr=False)
    _system: str | None = field(default=None, repr=False)
    _point: _Point | None = field(
        default=None, repr=False
    )  # what the current thread's last call left
    _run: str | None = field(default=None, repr=False)  # the record the current thread serves
    _where: str | None = field(default=None, repr=False)  # the directory every call's child runs in
    _runs: dict[str, dict] = field(default_factory=dict, repr=False)  # the other records' threads

    def __post_init__(self) -> None:
        super().__post_init__()
        if not _SERVER.fullmatch(self.server):
            raise CodexError(
                f"{self.server!r} cannot name the server: the CLI's configuration keys take "
                "letters, digits, '_' and '-'"
            )

    async def __call__(self, messages: list[Message]) -> str:
        _refuse_images(messages, CodexError)
        system = messages[0].content if messages and messages[0].role == "system" else ""
        body = messages[1:] if system else messages
        run = messages[0].run if messages else None
        actor, live = self.actor, None
        if actor is not None:
            # the turn's tools are checked before anything is sent: a run the actor does not hold
            # live, or handlers that cannot be offered, end the call with nothing gone out and
            # nothing changed
            live = actor.runs.get(run) if run is not None else None
            if live is None:
                raise CodexError(f"{actor.name} has no live run {run!r} for the session to act in")
        usage_total: Counter = Counter()
        notes: list[str] = []
        t0 = time.monotonic()
        error: str | None = None
        try:
            program = await self._program()
        except (
            CodexError
        ) as e:  # no attempt went out; the call still lands its envelope (lion1 ADR-0009/C5)
            self.calls.append(
                {**self._envelope(usage_total, notes, t0, 0), "error": _clipped(str(e))}
            )
            raise
        if actor is not None and live is not None:
            try:
                ToolServer(actor, run, live.turn, name=self.server)
            except ToolServerError as e:
                raise CodexError(f"the turn's tools cannot be offered: {e}") from None
        if run is not None:
            # one thread per record: the actor names the run on every message, and this backend
            # keeps a thread per run id, so two runs through one backend never share one
            self._switch(run)
        first = next((m for m in body if m.name is not None), None)
        opened = self._point.content[0][:2] if self._point and self._point.content else None
        if (
            run is None
            and (self.sent or opened is not None)
            and (
                system != self._system
                or (opened is not None and body and (body[0].name, hash(body[0].content)) != opened)
                or (
                    first is not None
                    and first.name in self.sent
                    and self.sent[first.name] != hash(first.content)
                )
            )
        ):
            # a caller that names no run: a view that opens with another entry than the thread did,
            # named or not, a first named entry already delivered with other content (entry names
            # start over at _in0 in every run), or another system prompt is a different run on this
            # backend. It gets its own thread; nothing is treated as sent.
            self.session_id, self.sent, self._last, self._point, self.base = (
                None,
                {},
                None,
                None,
                None,
            )
        self._system = system
        # decided on the view without its last entry when that entry is new (the notification the
        # actor wrote after asking `plan`), so the call does what the notification told
        held = {(n, h) for n, h, _ in self._point.content} if self._point else set()
        tail: list[Message] = []
        if body and (body[-1].name, hash(body[-1].content)) not in held:
            body, tail = body[:-1], body[-1:]
        forced = any(
            m.spec == "fold" and (m.name, hash(m.content)) not in held for m in body + tail
        )
        step = self._step(body, tail, forced)
        if step.kind == "full":
            self.restarts += 1
        scratch = Path(tempfile.mkdtemp(prefix="lionagi-codex-"))
        sent = 0  # attempts that were started
        answered = 0  # attempts that came back, billed whether or not they answered
        resumed = False  # an attempt went out on the thread held; the CLI may have kept its prompt
        unknown = False  # an attempt's share could not be read off the thread's totals
        text, totals, raw, thread, usage = None, {}, {}, None, {}
        try:
            cwd = self._cwd()
            (scratch / "instructions.md").write_text(system or INSTRUCTIONS)
            (scratch / "models.json").write_text(program.catalog)
            for attempt in range(self.retries + 1):
                if attempt and step.base is not None:
                    whole = body + tail
                    step = _Step("full", None, whole, _prompt(whole), 0, None)
                    notes.append("the retry starts a new thread from the whole view")
                server = None
                if actor is not None and live is not None:
                    # each attempt's own server: it takes one connection, the program's
                    server = ToolServer(actor, run, live.turn, name=self.server)
                    try:
                        await server.start()
                    except (OSError, ToolServerError) as e:
                        error = f"the turn's tool server could not open: {type(e).__name__}: {e}"
                        break
                argv = self._thread_argv(
                    program.file,
                    scratch,
                    step.base.id if step.base is not None else None,
                    _served(server) if server is not None else None,
                )
                try:
                    error = await self._others(argv, scratch, cwd, server)
                    if error is not None:  # nothing went out: the thread held is as it was
                        break
                    resumed = resumed or step.base is not None
                    sent += 1
                    text, totals, failure, seen, raw, thread = await self._attempt(
                        step.prompt.encode(), scratch, argv, cwd
                    )
                finally:
                    if server is not None:
                        await server.close()
                answered += 1
                usage, lost = _share(totals, step.base.envelope if step.base is not None else None)
                unknown = unknown or lost
                usage_total.update(usage)
                notes += seen
                if server is not None:
                    offered = {tool["name"] for tool in server.tools}
                    turned = _refused(raw.get("stream", ""), server.name, offered)
                    if server.refused or turned:
                        error = (
                            f"the turn's tool server refused {len(server.refused)} connection(s) "
                            f"({'; '.join(server.refused)})"
                            if server.refused
                            else f"codex refused {len(turned)} call(s) to the turn's tools before "
                            f"they reached them ({'; '.join(turned)})"
                        ) + ": the program may not have reached its tools"
                        break
                if text is not None:
                    break
                notes.append(f"attempt {attempt + 1} failed: {failure}")
                # an attempt whose model called a tool is not tried again: its handlers have run
                if (
                    attempt < self.retries
                    and (server is None or not server.called)
                    and _transient(failure)
                ):
                    await asyncio.sleep(2.0 * 2**attempt)
                    continue
                error = f"codex {failure}"
                break
        except BaseException as e:
            # a cancel, or anything raised out of an attempt: the thread it went out on is not gone
            # on from, and the attempts that came back still land their usage on `calls`
            # (lion1 ADR-0009/C5)
            if resumed:
                self._keep(run, _NO_THREAD)
            if answered:
                envelope = {
                    **self._envelope(usage_total, notes, t0, sent),
                    "error": _cause(e),
                }
                if unknown or sent > answered:  # the attempt it ended in was never read
                    envelope["usage_unknown"] = True
                self.calls.append(envelope)
            raise
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        chars = (step.base.chars if step.base is not None else 0) + len(step.prompt)
        envelope = {
            **self._envelope(usage_total, notes, t0, sent),
            "thread_id": thread,
            "step": step.kind,  # what the answering attempt did: a retry can start over
            "prompt_chars": chars,
            "cumulative": totals,  # the thread's running totals, as the stream printed them
        }
        if unknown:
            # a total missing, or below the call before: that attempt's share is left out, never guessed
            envelope["usage_unknown"] = True
        if error is not None:
            if resumed:
                self._keep(run, _NO_THREAD)
            self.calls.append(
                {**envelope, "error": _clipped(error), **{k: _clipped(v) for k, v in raw.items()}}
            )
            raise CodexError(error)
        metered, last = self._meter(thread)
        envelope.update(metered)
        # the prompt the answering attempt stood in, cache read included (lion1 ADR-0009/C2): the input
        # count of the last request the thread's session file holds. Without it, a chat's call is one
        # request, so its share of the thread's input is that prompt; an acting call makes a request per
        # round of tool calls and its share sums them, which is no prompt's size, so none is handed
        # back. The envelope carries it too: its `usage` sums the attempts, and a log's reader needs it
        count = last if last is not None else usage.get("input_tokens") if actor is None else None
        envelope["prompt_tokens"] = count
        self.calls.append(envelope)
        if thread is None:
            # a stream that named no thread leaves nothing to resume: the next call starts over
            self._keep(run, _NO_THREAD)
            return Reply(text, prompt_tokens=count)
        base = step.base
        content = (base.content if base is not None else ()) + tuple(
            (m.name, hash(m.content), len(m.content)) for m in step.sends
        )
        content += ((_REPLY, hash(text), len(text)),)
        point = _Point(thread, content, chars + len(text), chars, count, totals, _clock())
        state = {"session_id": thread, "sent": _named(content), "_last": envelope, "_point": point}
        if base is None and count is not None:
            state["base"] = (count, chars)
        self._keep(run, state)
        return Reply(text, prompt_tokens=count)

    def plan(
        self, view: list[Message], *, forced: bool = False, run: str | None = None
    ) -> SessionPlan:
        """What the next call on this view does, asked before the notification is written: whether
        the thread is started over, what it holds beyond the view, and the count it will stand in
        (lion1 ADR-0009/C7). The call decides the same on the same view, unless the thread's cache life
        ends between the two. `run` names the record even when its view is still empty, so another
        run's thread is never the one planned."""
        run = run if run is not None else view[0].run if view else None
        if run is not None:
            self._switch(run)
        step = self._step(list(view), [], forced)
        beyond = _beyond(view, self._point.content) if self._point is not None else 0
        return SessionPlan(step.kind == "full", max(0, beyond) // 4, step.tokens)

    def _step(self, view: list[Message], tail: list[Message], forced: bool) -> _Step:
        """The call's step: start a thread, go on in it, or start over from the whole view (`full`).
        `view` decides; `tail`, new either way, rides whatever is sent."""
        cur = self._point
        if cur is None:
            tokens = None
            if self.base is not None:
                tokens = self.base[0] + (len(_prompt(view)) - self.base[1]) // 4
            return _Step("start", None, view + tail, _prompt(view + tail), 0, tokens)
        new = _new(view, cur.content)
        sends = new + [m for m in _new(tail, cur.content) if m not in new] or (view + tail)[-1:]
        cont = _Step("continue", cur, sends, _plain(sends), 0, None)
        kept = cur.chars + len(_plain(new))  # what the thread holds going on, the tail aside
        if cur.count is not None:
            cont.tokens = cur.count + (kept - cur.prompt) // 4
        if not forced and _prefix(cur.content, view) is not None:
            return cont
        whole = len(_prompt(view))
        tokens = None if self.base is None else self.base[0] + (whole - self.base[1]) // 4
        full = _Step("full", None, view + tail, _prompt(view + tail), kept - whole, tokens)
        if forced:
            return full
        # the view changed under the thread: starting over, priced against going on. What it sends
        # outside the cache beyond going on's: the whole view and the instructions, less what going
        # on would send anyway, and less the thread itself once its cache life has passed
        system = len(self._system or "")
        stale = system + cur.chars if _clock() - cur.read >= _CACHE_TTL_S else 0
        writes = system + whole - len(_plain(new)) - stale
        if full.frees > 0 and self.payback * full.frees >= _FRESH_OVER_CACHED * writes:
            return full
        return cont

    def _cwd(self) -> Path:
        """The one directory every call's child runs in, holding the scratch AGENTS.md. A thread
        resumed in another directory is sent that directory's AGENTS.md again, and keeps it: about
        90 tokens a turn, measured. Each call's own files stay in its scratch, named by path. The
        directory goes when the backend is collected or the interpreter exits."""
        if self._where is None or not os.path.isdir(self._where):
            self._where = tempfile.mkdtemp(prefix="lionagi-codex-session-")
            (Path(self._where) / "AGENTS.md").write_text(SCRATCH_AGENTS_MD)
            weakref.finalize(self, shutil.rmtree, self._where, ignore_errors=True)
        return Path(self._where)

    def _thread_argv(
        self, file: str, scratch: Path, thread: str | None, served: list[str] | None = None
    ) -> list[str]:
        """A persisted `exec`, or its `resume` of `thread`. The resume form takes no `--sandbox` and no
        `-C`: the sandbox goes by its config key in both forms, the directory by the child's own."""
        return [
            file,
            "exec",
            *(("resume", thread) if thread is not None else ()),
            "--json",
            "--ignore-user-config",
            "--skip-git-repo-check",
            "-c",
            'sandbox_mode="read-only"',
            *self._flags(scratch, served),
        ]

    def _meter(self, thread: str | None) -> tuple[dict, int | None]:
        """The model's context window and the plan's rate limits, as the CLI last wrote them in the
        thread's session file, and the input count of the last request it counted there, cache read
        included. Nothing when the file is not found or not read: its layout is the CLI's own, and a
        subscription has no other spend figure. The file is under the child's home: `home`, else the
        CODEX_HOME of the child's environment, else `.codex` in its HOME."""
        if thread is None or not _THREAD.fullmatch(thread):
            return {}, None
        try:
            (path,) = (_codex_home(self._env()) / "sessions").glob(
                f"*/*/*/rollout-*-{thread}.jsonl"
            )
            with path.open("rb") as f:
                f.seek(max(0, path.stat().st_size - _TAIL))
                lines = f.read().decode(errors="replace").split("\n")
        except (OSError, ValueError):
            return {}, None
        for line in reversed(lines):
            try:
                payload = json.loads(line)["payload"]
                if payload["type"] != "token_count":
                    continue
            except (ValueError, KeyError, TypeError, RecursionError):
                continue
            out = {}
            info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
            window = info.get("model_context_window")
            if isinstance(window, int) and not isinstance(window, bool):
                out["context_window"] = window
            if isinstance(payload.get("rate_limits"), dict):
                out["rate_limits"] = payload["rate_limits"]
            request = info.get("last_token_usage")
            count = request.get("input_tokens") if isinstance(request, dict) else None
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                count = None
            return out, count
        return {}, None

    def _keep(self, run: str | None, state: dict) -> None:
        """`state` onto `run`'s thread: this backend's own fields when that run is the current one,
        else where another run's call parked it while this call was out."""
        for key, value in state.items():
            if run is None or run == self._run:
                setattr(self, key, value)
            else:
                self._runs[run][key] = value

    def _switch(self, run: str) -> None:
        """Make `run`'s thread the current one, parking the thread of the run served before."""
        if run == self._run:
            return
        keys = ("session_id", "sent", "_last", "_system", "_point", "base")
        if self._run is not None:
            self._runs[self._run] = {k: getattr(self, k) for k in keys}
        saved = self._runs.pop(run, None)
        if saved is not None:
            for k in keys:
                setattr(self, k, saved[k])
        elif self._run is not None or self.sent:
            self.session_id, self.sent, self._last, self._system = None, {}, None, None
            self._point, self.base = None, None
        self._run = run


_NO_THREAD = {
    "session_id": None,
    "sent": {},
    "_last": None,
    "_point": None,
}  # nothing to go on from


def _codex_home(env: dict[str, str]) -> Path:
    """The home a CLI started in `env` reads its login from and keeps its sessions in."""
    return Path(env.get("CODEX_HOME") or Path(env.get("HOME") or Path.home()) / ".codex")


def _cause(e: BaseException) -> str:
    """What a call's envelope says ended it when something was raised out of an attempt."""
    return "cancelled" if isinstance(e, CancelledError) else _clipped(f"{type(e).__name__}: {e}")


def _counts(totals: dict) -> dict[str, int]:
    """The totals that are counts: whole numbers, none below zero."""
    return {
        k: v for k, v in totals.items() if isinstance(v, int) and not isinstance(v, bool) and v >= 0
    }


def _transient(failure: str) -> bool:
    """Whether an attempt that ended in `failure` is worth another. One whose program could not be
    started is not, and its text names the program's path, which may hold any of `TRANSIENT`."""
    if failure.startswith("no message"):
        return True
    if failure.startswith(_UNSTARTED) or AUTH.search(failure):
        return False
    return any(t in failure for t in TRANSIENT)


def _share(totals: dict, prev: dict | None) -> tuple[dict, bool]:
    """What one attempt used, and whether any of it could not be told. A new thread's totals are its
    own. A resumed thread's are running totals, read against the totals of the call it resumed
    (`prev`): a total missing on either side, or below the one before, leaves that figure out, never
    negative. The input and its cached part are told together or not at all, since the fresh input
    is their difference, and a cached part above its input tells neither. An attempt that did not
    print the input, its cached part and the output has not told what it used, nor has one with a
    figure that is no count, here or in the call it resumed."""
    usage = _counts(totals)
    known = totals.keys() | {"input_tokens", "cached_input_tokens", "output_tokens"}
    if prev is not None:
        before = _counts(prev)
        known |= prev.keys()
        usage = {k: now - before[k] for k, now in usage.items() if k in before and now >= before[k]}
    # an input left out reads as below any cached part, a cached part left out as above any input
    if usage.get("input_tokens", -1) < usage.get("cached_input_tokens", float("inf")):
        usage.pop("input_tokens", None)
        usage.pop("cached_input_tokens", None)
    return usage, usage.keys() != known


def _offered(node: object, group: str = "") -> Iterator[str]:
    """The name of every tool defined anywhere in a request, one in a group after the group's, and the type
    of one with no name. A group that names no tool counts by its own name. A tool's own schema is not looked into. The group `functions` is where the CLI puts
    the tools that stand alone in its other form of a request, so its name is left out."""
    if isinstance(node, list):
        for item in node:
            yield from _offered(item)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key != "tools" or value is None:
                yield from _offered(value)
                continue
            for tool in value if isinstance(value, list) else [value]:
                if not isinstance(tool, dict):
                    yield f"{group}{tool}"
                    continue
                said = f"{group}{tool.get('name') or tool.get('type')}"
                if tool.get("tools") and isinstance(tool["tools"], list):
                    inner = "" if said == "functions" else f"{said}."
                    yield from _offered({"tools": tool["tools"]}, inner)
                else:
                    yield said


def _served(server: ToolServer) -> list[str]:
    """The flags that hand the CLI the turn's server as `mcp_servers.<name>`: the bridge's command,
    arguments and environment (the secret by the path of its file: a command line is every process's
    to read), its tools approved, and no approval asked of anyone. Without the approval `codex exec`
    refuses every call to the server before it reaches it (measured on 0.177.1). Each value is a TOML
    literal, as `-c` reads it; a JSON string is one."""
    entry = server.bridge(secret_file=True)
    key = f"mcp_servers.{server.name}"
    env = ", ".join(f"{name} = {json.dumps(value)}" for name, value in entry["env"].items())
    return [
        "-c",
        f"{key}.command={json.dumps(entry['command'])}",
        "-c",
        f"{key}.args={json.dumps(entry['args'])}",
        "-c",
        f"{key}.env={{{env}}}",
        "-c",
        f'{key}.default_tools_approval_mode="approve"',
        "-c",
        'approval_policy="never"',
    ]


def _refused(stream: str, server: str, tools: set[str]) -> list[str]:
    """What the CLI itself said of each call to one of the turn's tools (`tools` on `server`) it
    refused before the call reached the server: an `mcp_tool_call` of that tool that failed with no
    result. A tool that answered with an error fails with that answer as its result (both measured
    on 0.177.1).

    The CLI also offers its model tools of its own that read a server's resources, under the same
    server's name. The turn's server has no resources and declines each such request, which fails
    the same way, with no result (measured on 0.177.1); nothing ran, and it is no refusal of the
    turn's tools, so it is not counted here."""
    said = []
    for line in stream.split("\n"):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):  # not JSON, or nested past the parser's depth
            continue
        if not isinstance(event, dict):  # JSON, and no event
            continue
        item = event.get("item")
        if (
            event.get("type") == "item.completed"
            and isinstance(item, dict)
            and item.get("type") == "mcp_tool_call"
            and item.get("status") == "failed"
            and item.get("result") is None
            and item.get("server") == server
            and isinstance(item.get("tool"), str)
            and item["tool"] in tools
        ):
            error = item.get("error")
            said.append(str(error.get("message") if isinstance(error, dict) else error)[:300])
    return said
