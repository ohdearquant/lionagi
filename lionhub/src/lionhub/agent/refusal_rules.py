# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Refusal rules from the ``guards:`` block of the settings, checked before a tool call.

The kinds are here and every value stays in the user's own settings. ``command_windows``
refuses named commands inside weekday time windows, ``commit_author`` refuses a commit whose
author or committer email does not hash to the configured SHA-256, ``secrets`` refuses
secret-shaped values, and ``addresses`` refuses email addresses outside an allow list.

The rules guard against a mistake and are not a boundary. A command is split the way a shell
would split it, erring toward a refusal, but an alias, a script file or an API call that does
the same thing is out of their reach. A refusal names the rule and the matched text, masked for
secrets and addresses, and goes to the caller only: nothing from a tool input is logged or
recorded here.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import os
import re
import shlex
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from lionagi._errors import ConfigurationError

__all__ = (
    "COMMIT_WRITING_COMMANDS",
    "CommandWindow",
    "Refusal",
    "RefusalRules",
    "parse_refusal_rules",
    "refusal_guard",
)

#: git subcommands that write a commit under the caller's identity.
COMMIT_WRITING_COMMANDS = frozenset(
    {"commit", "merge", "cherry-pick", "revert", "rebase", "am", "commit-tree", "pull"}
)

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_GLOBAL_KEYS = frozenset(
    {"email_in_headers", "command_windows", "commit_author", "secrets", "addresses"}
)
# A trusted project layer may add refusals only. Its email_in_headers stays unread, as before:
# that guard reads the global layer alone.
_PROJECT_KEYS = frozenset({"email_in_headers", "command_windows", "secrets", "addresses"})
_WINDOW_KEYS = frozenset({"name", "commands", "days", "start", "end", "timezone", "note"})

_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_SHELL_ARG_OPTIONS = frozenset({"-o", "+o", "-O", "+O"})
# A script file that is the shell's own standard input: the here-document is still what runs.
_STDIN_SCRIPTS = frozenset({"/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"})
_PLAIN_WRAPPERS = frozenset({"command", "builtin", "nohup", "exec", "time"})
_SUDO_ARG_OPTIONS = frozenset(
    {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "-T"}
    | {"--user", "--group", "--host", "--prompt", "--chdir", "--other-user"}
)
_ENV_ARG_OPTIONS = frozenset({"-u", "--unset", "-C", "--chdir"})
_XARGS_ARG_OPTIONS = frozenset({"-a", "-d", "-E", "-e", "-I", "-i", "-L", "-l", "-n", "-P", "-s"})
_GIT_ARG_OPTIONS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
)
# The program asked for a commit's identity, found on the PATH of the environment the command
# runs with, as the command itself would find it.
_GIT_PROGRAM: tuple[str, ...] = ("git",)
_DIRECTORY_COMMANDS = frozenset({"cd", "pushd", "popd"})
_SEPARATOR_CHARS = frozenset(";&|()<>")
_WORD_BREAKS = frozenset(" \t;&|()<>")
# A prepared command holds this mark, and a number, where a substitution read in place stood.
_BODY_MARK = "\x00"
_BODY = re.compile(_BODY_MARK + "([0-9]+)")
_HEREDOC_BODY = re.compile(_BODY_MARK + "h([0-9]+)")
_HEREDOC = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|(\\?)([^\s;&|()<>'\"]+))")
_PATCH_BEGIN = "*** Begin Patch"
_PATCH_END = "*** End Patch"
_PATCH_NEW_NAMES = ("*** Add File: ", "*** Move to: ")

_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_IDENTITY_ASSIGNMENT = re.compile(r"(?:GIT_AUTHOR_\w*|GIT_COMMITTER_\w*|GIT_CONFIG\w*|EMAIL)=")
# Variables that move the repository git reads, as --git-dir and --work-tree do.
_REPOSITORY_ASSIGNMENT = re.compile(r"(?:GIT_DIR|GIT_WORK_TREE|GIT_COMMON_DIR)=")
_IDENTITY_KEY = re.compile(r"(?:user|author|committer)\.(?:email|name)", re.IGNORECASE)
_GIT_WORD = re.compile(r"(?<![\w-])git(?![\w-])")
_LITERAL_PATH = re.compile(r"[^$`*?\[\]{}]+")
_CLOCK = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_DOMAIN = r"(?:[A-Za-z0-9-]{1,63}\.)+[A-Za-z]{2,63}"
_ADDRESS = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@(" + _DOMAIN + r")(?![A-Za-z0-9-])"
)
_ALLOWED_DOMAIN = re.compile("@" + _DOMAIN)
_IDENT_EMAIL = re.compile(r"<([^<>]*)>")

_SECRET_PATTERNS = (
    ("an Anthropic key", re.compile(r"(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{20,}")),
    ("an API key", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}")),
    ("a GitHub token", re.compile(r"(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{30,}")),
    ("a GitHub token", re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{30,}")),
    ("a Slack token", re.compile(r"(?<![A-Za-z0-9_-])xox[abprs]-[A-Za-z0-9-]{10,}")),
    ("an AWS access key id", re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])")),
    ("a Google API key", re.compile(r"(?<![A-Za-z0-9_-])AIza[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])")),
    ("a private key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
)


@dataclass(frozen=True)
class Refusal:
    """One refusal: the rule that made it and the message for the caller."""

    rule: str
    message: str


@dataclass(frozen=True)
class CommandWindow:
    """Named commands refused on the given weekdays from ``start`` up to ``end``, local time."""

    name: str
    commands: tuple[tuple[str, ...], ...]
    days: frozenset[int]
    start: _dt.time
    end: _dt.time
    zone: ZoneInfo
    note: str | None = None

    def is_open(self, now: _dt.datetime) -> bool:
        """Whether the window holds the instant *now* (an aware datetime)."""
        local = now.astimezone(self.zone)
        return local.weekday() in self.days and self.start <= local.time() < self.end


@dataclass(frozen=True)
class RefusalRules:
    """The parsed rules; false when the settings configure none."""

    windows: tuple[CommandWindow, ...] = ()
    author_sha256: str | None = None
    author_note: str | None = None
    secrets: bool = False
    secrets_note: str | None = None
    addresses: bool = False
    allowed_addresses: frozenset[str] = frozenset()
    allowed_domains: frozenset[str] = frozenset()
    addresses_note: str | None = None

    def __bool__(self) -> bool:
        return bool(self.windows or self.author_sha256 or self.secrets or self.addresses)

    def check(
        self,
        *,
        command: str | None = None,
        texts: Sequence[str] = (),
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        now: _dt.datetime | None = None,
    ) -> Refusal | None:
        """The first refusal for one tool call, or None.

        *command* is a shell command line: it is checked against the command rules and scanned
        as text. *texts* are the call's other text, such as a file's new content. *cwd* and *env*
        are where and with what the command would run; ``commit_author`` asks git there. *now*
        defaults to the current time.
        """
        if command is not None and (self.windows or self.author_sha256):
            refusal = self._check_command(command, cwd, env, now)
            if refusal is not None:
                return refusal
        scanned = [command, *texts] if command is not None else list(texts)
        for text in map(_added_text, scanned):
            if self.secrets:
                refusal = self._check_secrets(text)
                if refusal is not None:
                    return refusal
            if self.addresses:
                refusal = self._check_addresses(text)
                if refusal is not None:
                    return refusal
        return None

    def _check_command(
        self,
        command: str,
        cwd: str | None,
        env: Mapping[str, str] | None,
        now: _dt.datetime | None,
    ) -> Refusal | None:
        unreadable = ""
        segments: list[_Segment] | None
        try:
            segments = _segments(command)
        except _UnreadableError as exc:
            segments, unreadable = None, str(exc)
        if self.windows:
            moment = now if now is not None else _dt.datetime.now(_dt.UTC)
            for window in self.windows:
                if not window.is_open(moment):
                    continue
                rule = f"command_windows[{window.name}]"
                if segments is None:
                    # Unsplit, a command is refused only when it names a listed command.
                    named = next(
                        (words for words in window.commands if _names(command, words)), None
                    )
                    if named is None:
                        continue
                    detail = (
                        f"the command cannot be read ({unreadable}) and names "
                        f"`{' '.join(named)}` while the window is open"
                    )
                    return Refusal("command_windows", _message(rule, detail, window.note))
                for segment in segments:
                    for named in window.commands:
                        if segment.argv[: len(named)] == named:
                            detail = f"`{' '.join(named)}` is refused while the window is open"
                            return Refusal("command_windows", _message(rule, detail, window.note))
        if not self.author_sha256:
            return None
        if segments is None:
            if _GIT_WORD.search(command) is None:
                return None
            detail = f"the command cannot be read ({unreadable}), so its commit identity is unknown"
            return Refusal("commit_author", _message("commit_author", detail, self.author_note))
        return self._check_author(segments, cwd, env)

    def _check_author(
        self, segments: list[_Segment], cwd: str | None, env: Mapping[str, str] | None
    ) -> Refusal | None:
        if not any(segment.writes_commit for segment in segments):
            return None
        for segment in segments:
            override = segment.identity_override()
            if override is not None:
                detail = f"the command sets the commit identity itself (`{override}`)"
                return Refusal("commit_author", _message("commit_author", detail, self.author_note))
            moved = segment.repository_override()
            if moved is not None:
                detail = (
                    f"the command moves the repository with `{moved}`, so the commit's identity "
                    "is not resolved"
                )
                return Refusal("commit_author", _message("commit_author", detail, self.author_note))
        directory = Path(cwd) if cwd else Path.cwd()
        run_env = dict(env) if env is not None else dict(os.environ)
        for segment in segments:
            if segment.argv and segment.argv[0] in _DIRECTORY_COMMANDS:
                target = segment.argv[1] if len(segment.argv) == 2 else None
                if (
                    segment.argv[0] == "popd"
                    or target is None
                    or target == "-"
                    or _LITERAL_PATH.fullmatch(target) is None
                ):
                    detail = (
                        f"`{' '.join(segment.argv)}` moves to a directory that is not written "
                        "out, so the commit's identity cannot be resolved"
                    )
                    return Refusal(
                        "commit_author", _message("commit_author", detail, self.author_note)
                    )
                directory = directory / os.path.expanduser(target)
                continue
            if segment.writes_commit:
                where = directory
                if segment.directory is not None:
                    if _LITERAL_PATH.fullmatch(segment.directory) is None:
                        detail = (
                            f"`{segment.directory}` is a directory that is not written out, so "
                            "the commit's identity cannot be resolved"
                        )
                        return Refusal(
                            "commit_author", _message("commit_author", detail, self.author_note)
                        )
                    where = directory / os.path.expanduser(segment.directory)
                refusal = self._check_identity(segment, where, run_env)
                if refusal is not None:
                    return refusal
        return None

    def _check_identity(
        self, segment: _Segment, directory: Path, env: dict[str, str]
    ) -> Refusal | None:
        def refuse(detail: str) -> Refusal:
            return Refusal("commit_author", _message("commit_author", detail, self.author_note))

        if not directory.is_dir():
            return refuse("the commit would run in a directory that does not exist")
        for variable, role in (
            ("GIT_AUTHOR_IDENT", "author"),
            ("GIT_COMMITTER_IDENT", "committer"),
        ):
            try:
                done = subprocess.run(  # noqa: S603 -- argv only, no shell
                    [*_GIT_PROGRAM, *segment.git_options, "var", variable],
                    cwd=directory,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return refuse(f"git could not name the commit's {role} ({type(exc).__name__})")
            match = _IDENT_EMAIL.search(done.stdout) if done.returncode == 0 else None
            if match is None:
                return refuse(f"git could not name the commit's {role}")
            email = match.group(1).strip().lower()
            if hashlib.sha256(email.encode()).hexdigest() != self.author_sha256:
                return refuse(
                    f"the commit's {role} email ({_mask(email)}) is not the configured identity"
                )
        return None

    def _check_secrets(self, text: str) -> Refusal | None:
        for label, pattern in _SECRET_PATTERNS:
            match = pattern.search(text)
            if match is not None:
                detail = f"the input holds {label} ({_mask(match.group(0))})"
                return Refusal("secrets", _message("secrets", detail, self.secrets_note))
        return None

    def _check_addresses(self, text: str) -> Refusal | None:
        for match in _ADDRESS.finditer(text):
            start, end = match.span()
            # An scp-style remote (git@host:path) and a URL's user part are not addresses.
            if text[end : end + 1] == ":" or text[max(0, start - 3) : start] == "://":
                continue
            address = match.group(0).lower()
            if address in self.allowed_addresses or match.group(1).lower() in self.allowed_domains:
                continue
            detail = f"the input holds an email address that is not allowed ({_mask(address)})"
            return Refusal("addresses", _message("addresses", detail, self.addresses_note))
        return None


def parse_refusal_rules(
    global_guards: object,
    project_guards: object = None,
    *,
    global_file: str | None = None,
    project_file: str | None = None,
) -> RefusalRules:
    """Parse the ``guards:`` block of the global layer and, when trusted, of the project layer.

    A trusted project layer adds refusals only: more ``command_windows`` entries, and ``secrets``
    or ``addresses`` switched on. Allow lists and ``commit_author`` come from the global layer
    alone, so a project can tighten the rules and never loosen them. A bad shape raises
    ConfigurationError naming the key and, when given, the file it was read from
    (*global_file* or *project_file*), and then no rule applies.
    """
    own = _layer(global_guards, "guards", global_file, own=True)
    project = _layer(project_guards, "the project's guards", project_file, own=False)
    return RefusalRules(
        windows=(*own.windows, *project.windows),
        author_sha256=own.author_sha256,
        author_note=own.author_note,
        secrets=own.secrets or project.secrets,
        secrets_note=own.secrets_note or project.secrets_note,
        addresses=own.addresses or project.addresses,
        allowed_addresses=own.allowed_addresses,
        allowed_domains=own.allowed_domains,
        addresses_note=own.addresses_note or project.addresses_note,
    )


def refusal_guard(rules: RefusalRules, workspace_root: str):
    """A ``security_pre`` handler for bash and the editor that applies *rules*.

    A bash command runs in *workspace_root* with this process's environment, which is where
    ``commit_author`` asks git for the identity.
    """
    from lionagi.ln.concurrency import run_sync

    async def guard_refusal_rules(tool_name: str, action: str, args: dict) -> dict | None:
        command: str | None = None
        texts: list[str] = []
        if tool_name in ("bash", "bash_tool"):
            value = args.get("command")
            command = value if isinstance(value, str) else None
        elif tool_name in ("editor", "editor_tool"):
            key = {"write": "content", "edit": "new_string"}.get(action)
            value = args.get(key) if key else None
            texts = [value] if isinstance(value, str) else []
        if command is None and not texts:
            return None
        check = partial(
            rules.check, command=command, texts=texts, cwd=workspace_root, env=dict(os.environ)
        )
        refusal = await run_sync(check)
        if refusal is not None:
            raise PermissionError(refusal.message)
        return None

    return guard_refusal_rules


# --- Reading a command ---------------------------------------------------------------------------


class _UnreadableError(ValueError):
    """A command that cannot be split the way a shell would split it."""


@dataclass(frozen=True)
class _Segment:
    """One simple command: argv with argv[0] by basename and git's global options taken out.

    ``directory`` is where a wrapper (``env -C``, ``sudo -D``) moves the command to run.
    """

    argv: tuple[str, ...]
    assignments: tuple[str, ...] = ()
    git_options: tuple[str, ...] = ()
    directory: str | None = None

    @property
    def writes_commit(self) -> bool:
        return (
            len(self.argv) > 1 and self.argv[0] == "git" and self.argv[1] in COMMIT_WRITING_COMMANDS
        )

    def repository_override(self) -> str | None:
        """The assignment in this command that moves the repository git reads, if any."""
        for word in (*self.assignments, *self.argv):
            match = _REPOSITORY_ASSIGNMENT.match(word)
            if match is not None:
                return match.group(0)
        return None

    def identity_override(self) -> str | None:
        """The part of this command that sets a commit identity, if any."""
        for word in (*self.assignments, *self.argv):
            match = _IDENTITY_ASSIGNMENT.match(word)
            if match is not None:
                return match.group(0)
        for option in self.git_options:
            match = _IDENTITY_KEY.search(option)
            if match is not None:
                return match.group(0)
        if self.writes_commit:
            for word in self.argv[2:]:
                if word.startswith("--author"):
                    return "--author"
        if len(self.argv) > 1 and self.argv[:2] == ("git", "config"):
            for word in self.argv[2:]:
                if _IDENTITY_KEY.fullmatch(word):
                    return f"git config {word}"
        return None


def _segments(command: str, depth: int = 0) -> list[_Segment]:
    """Split *command* into simple commands, erring toward more of them.

    Command substitutions, backticks and newlines separate segments, and so do ``;``, ``&``,
    ``|``, parentheses and redirections, so a grouped or substituted command is read as one of
    its own, inside double quotes and unquoted here-documents too. Comments and here-document
    bodies are not commands and are left out. A quoted separator standing alone also separates,
    which can only add a refusal.
    """
    text, bodies = _prepare(command)
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError as exc:
        raise _UnreadableError(str(exc)) from exc
    segments: list[_Segment] = []
    words: list[str] = []
    heredoc: int | None = None
    for token in (*tokens, ";"):
        mark = None if words else _BODY.fullmatch(token)
        owned = _HEREDOC_BODY.fullmatch(token)
        if token and set(token) <= _SEPARATOR_CHARS:
            if words:
                simple = _simple(words, depth)
                segments.extend(simple)
                # A here-document given to a shell is the script it runs: one level, as -c.
                if heredoc is not None and depth == 0 and simple and _runs_stdin(simple[-1]):
                    segments.extend(_segments(bodies[heredoc], depth + 1))
            words = []
            heredoc = None
        elif owned is not None:
            heredoc = int(owned.group(1))
        elif mark is not None:
            segments.extend(_segments(bodies[int(mark.group(1))], depth))
        else:
            words.append(token)
    return segments


def _prepare(command: str) -> tuple[str, list[str]]:
    """*command* as the splitter reads it, and the substitutions it marks.

    Outside quotes a comment is dropped, a newline becomes a separator, ``$(`` and a backtick
    become separators, and a here-document's body is taken out after its line, with a mark left
    beside the command it is given to. A substitution inside double quotes, or in the body of a
    here-document whose delimiter is not quoted, is taken out, and a mark stands in its place as
    a segment of its own.
    """
    if _BODY_MARK in command:
        raise _UnreadableError("the command holds a NUL character")
    out: list[str] = []
    bodies: list[str] = []
    heredocs: list[tuple[int, str, bool, bool]] = []
    quote = ""
    word_start = True
    index = 0
    while index < len(command):
        char = command[index]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif command.startswith("\\\n", index):
            index += 2
            continue
        elif char == "\\":
            out.append(command[index : index + 2])
            index += 2
            word_start = False
            continue
        elif quote == '"' and (char == "`" or command.startswith("$(", index)):
            body, index = _substitution(command, index)
            out.append(f'" ; {_BODY_MARK}{len(bodies)} ; "')
            bodies.append(body)
            continue
        elif quote == '"':
            quote = "" if char == '"' else quote
        elif char == "#" and word_start:
            end = command.find("\n", index)
            index = len(command) if end < 0 else end
            continue
        elif char == "\n":
            out.append(" ; ")
            index += 1
            for slot, delimiter, strip, expands in heredocs:
                body, index = _heredoc_body(command, index, delimiter, strip)
                bodies[slot] = body
                for found in _substitutions_in(body) if expands else ():
                    out.append(f"{_BODY_MARK}{len(bodies)} ; ")
                    bodies.append(found)
            heredocs = []
            word_start = True
            continue
        elif command.startswith("<<", index) and not command.startswith("<<<", index):
            match = _HEREDOC.match(command, index)
            if match is None:
                raise _UnreadableError("a here-document has no delimiter")
            strip, single, double, escaped, bare = match.groups()
            delimiter = next(part for part in (single, double, bare) if part is not None)
            heredocs.append((len(bodies), delimiter, bool(strip), bare is not None and not escaped))
            out.append(f" {_BODY_MARK}h{len(bodies)} < ")
            bodies.append("")
            index = match.end()
            word_start = True
            continue
        elif char == "`" or command.startswith("$(", index):
            out.append(" ; " if char == "`" else " ( ")
            index += 1 if char == "`" else 2
            word_start = True
            continue
        elif char in "'\"":
            quote = char
        out.append(char)
        word_start = quote == "" and char in _WORD_BREAKS
        index += 1
    return "".join(out), bodies


def _substitution(text: str, index: int) -> tuple[str, int]:
    """The command a ``$(...)`` or backtick substitution at *index* runs, and where it ends."""
    if text[index] == "`":
        end = index + 1
        while end < len(text) and text[end] != "`":
            end += 2 if text[end] == "\\" else 1
        if end >= len(text):
            raise _UnreadableError("a backtick substitution is not closed")
        return text[index + 1 : end], end + 1
    depth, end = 1, index + 2
    while end < len(text):
        char = text[end]
        if char == "\\":
            end += 2
            continue
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth == 0:
            return text[index + 2 : end], end + 1
        end += 1
    raise _UnreadableError("a command substitution is not closed")


def _substitutions_in(text: str) -> Iterator[str]:
    """The commands the substitutions in a here-document's body run."""
    index = 0
    while index < len(text):
        if text[index] == "\\":
            index += 2
        elif text[index] == "`" or text.startswith("$(", index):
            body, index = _substitution(text, index)
            yield body
        else:
            index += 1


def _heredoc_body(command: str, index: int, delimiter: str, strip: bool) -> tuple[str, int]:
    """The body of a here-document starting at *index*, and where the command goes on."""
    lines: list[str] = []
    while index < len(command):
        end = command.find("\n", index)
        stop = len(command) if end < 0 else end
        line = command[index:stop]
        index = stop + 1
        if (line.lstrip("\t") if strip else line) == delimiter:
            return "\n".join(lines), index
        lines.append(line)
    raise _UnreadableError(f"the here-document {delimiter!r} is not closed")


def _simple(words: list[str], depth: int) -> list[_Segment]:
    assignments: list[str] = []
    directory: str | None = None
    index = 0
    while index < len(words):
        word = words[index]
        head = Path(word).name
        if word in ("{", "}", "!"):
            index += 1
        elif _ASSIGNMENT.match(word):
            assignments.append(word)
            index += 1
        elif head in _PLAIN_WRAPPERS:
            index = _skip_options(words, index + 1, frozenset())
        elif head == "sudo":
            end = _skip_options(words, index + 1, _SUDO_ARG_OPTIONS)
            directory = _option_value(words[index + 1 : end], "-D", "--chdir") or directory
            index = end
        elif head == "xargs":
            index = _skip_options(words, index + 1, _XARGS_ARG_OPTIONS)
        elif head == "env":
            start = index = index + 1
            while index < len(words) and (
                words[index].startswith("-") or _ASSIGNMENT.match(words[index])
            ):
                if _ASSIGNMENT.match(words[index]):
                    assignments.append(words[index])
                elif words[index] in _ENV_ARG_OPTIONS:
                    index += 1
                index += 1
            directory = _option_value(words[start:index], "-C", "--chdir") or directory
        else:
            break
    argv = words[index:]
    while argv and argv[-1] == "}":
        argv.pop()
    if not argv:
        return [_Segment((), tuple(assignments))] if assignments else []
    argv = [Path(argv[0]).name, *argv[1:]]
    segments: list[_Segment] = []
    if depth == 0 and argv[0] in _SHELLS:
        script = _shell_script(argv)
        if script is not None:
            segments.extend(_segments(script, depth + 1))
    elif depth == 0 and argv[0] == "eval":
        segments.extend(_segments(" ".join(argv[1:]), depth + 1))
    segments.append(_segment(argv, assignments, directory))
    return segments


def _skip_options(words: list[str], index: int, with_argument: frozenset[str]) -> int:
    while index < len(words) and words[index].startswith("-") and words[index] != "-":
        option = words[index]
        index += 1
        if option == "--":
            break
        if option in with_argument:
            index += 1
    return index


def _shell_script(argv: list[str]) -> str | None:
    """The string a ``sh -c STRING`` runs, or None."""
    index = 1
    while index < len(argv):
        word = argv[index]
        if word in _SHELL_ARG_OPTIONS:
            index += 2
            continue
        if word == "--" or not word.startswith(("-", "+")):
            return None
        if not word.startswith("--") and "c" in word[1:]:
            return argv[index + 1] if index + 1 < len(argv) else None
        index += 1
    return None


def _runs_stdin(segment: _Segment) -> bool:
    """Whether *segment* is a shell that reads its script from standard input: bare, with
    ``-s``, or with standard input named as its script file, and without ``-c``."""
    argv = segment.argv
    if not argv or argv[0] not in _SHELLS:
        return False
    index = 1
    while index < len(argv):
        word = argv[index]
        if word in _SHELL_ARG_OPTIONS:
            index += 2
            continue
        if word == "--":
            return index + 1 >= len(argv) or argv[index + 1] in _STDIN_SCRIPTS
        if not word.startswith(("-", "+")):
            return word in _STDIN_SCRIPTS
        if not word.startswith("--") and "s" in word[1:]:
            return True
        if not word.startswith("--") and "c" in word[1:]:
            return False
        index += 1
    return True


def _option_value(options: list[str], short: str, long: str) -> str | None:
    """The last value given to an option written ``-C DIR``, ``-CDIR`` or ``--chdir=DIR``."""
    value = None
    for position, option in enumerate(options):
        if option in (short, long):
            value = options[position + 1] if position + 1 < len(options) else value
        elif option.startswith(long + "="):
            value = option[len(long) + 1 :]
        elif option.startswith(short) and not option.startswith("--"):
            value = option[len(short) :]
    return value


def _segment(argv: list[str], assignments: list[str], directory: str | None = None) -> _Segment:
    if argv[0] != "git":
        return _Segment(tuple(argv), tuple(assignments), directory=directory)
    options: list[str] = []
    rest = argv[1:]
    while rest and rest[0].startswith("-"):
        option = rest.pop(0)
        options.append(option)
        if option in _GIT_ARG_OPTIONS and rest:
            options.append(rest.pop(0))
    return _Segment(("git", *rest), tuple(assignments), tuple(options), directory)


def _names(text: str, named: tuple[str, ...]) -> bool:
    """Whether each word of the listed command *named* stands as a word in *text*."""
    return all(re.search(rf"(?<![\w-]){re.escape(word)}(?![\w-])", text) for word in named)


def _added_text(text: str) -> str:
    """*text* with each ``*** Begin Patch`` patch in it cut down to what the patch adds.

    A patch's removed lines (``-``) and context lines (a space) hold text the file already has,
    so they are left out, as an edit's ``old_string`` is, and a patch can take a leaked value
    out. Added lines (``+``) and the names of added or moved files are read.
    """
    if _PATCH_BEGIN not in text:
        return text
    kept: list[str] = []
    inside = False
    for line in text.split("\n"):
        if not inside:
            inside = _PATCH_BEGIN in line
            kept.append(line)
        elif line.startswith(_PATCH_END):
            inside = False
            kept.append(line)
        elif line.startswith("+"):
            kept.append(line[1:])
        elif line.startswith(_PATCH_NEW_NAMES) or not line.startswith(("-", " ", "@@", "*** ")):
            kept.append(line)
    return "\n".join(kept)


# --- Reading the settings ------------------------------------------------------------------------


def _block(value: object, where: str, keys: frozenset[str]) -> Mapping[str, object]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigurationError(f"{where} must be a mapping")
    if "destructive" in value:
        raise ConfigurationError(
            f"{where}.destructive is not a setting: the destructive-command guard is always on "
            "for a secure agent"
        )
    for key in value:
        if key in keys:
            continue
        if key in _GLOBAL_KEYS:
            raise ConfigurationError(f"{where}.{key} is read from the user's own settings only")
        raise ConfigurationError(f"{where} has an unknown key {key!r}; known: {sorted(keys)}")
    return value


def _options(value: object, where: str, keys: set[str]) -> Mapping[str, object]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigurationError(f"{where} must be a mapping")
    unknown = sorted(str(key) for key in value if key not in keys)
    if unknown:
        raise ConfigurationError(f"{where} has unknown keys {unknown}; known: {sorted(keys)}")
    return value


def _note(options: Mapping[str, object], where: str) -> str | None:
    note = options.get("note")
    if note is not None and not isinstance(note, str):
        raise ConfigurationError(f"{where}.note must be text")
    return note or None


def _layer(value: object, where: str, file: str | None, *, own: bool) -> RefusalRules:
    """The rules one layer's ``guards`` block writes; an error names *file* when given."""
    try:
        return _parse_layer(value, where, own=own)
    except ConfigurationError as exc:
        if file is None:
            raise
        raise ConfigurationError(f"{exc} (read from {file})") from exc


def _parse_layer(value: object, where: str, *, own: bool) -> RefusalRules:
    block = _block(value, where, _GLOBAL_KEYS if own else _PROJECT_KEYS)
    author_sha256 = author_note = None
    if "commit_author" in block:
        at = f"{where}.commit_author"
        author = _options(block["commit_author"], at, {"email_sha256", "note"})
        digest = author.get("email_sha256")
        if not isinstance(digest, str) or _SHA256.fullmatch(digest.lower()) is None:
            raise ConfigurationError(
                f"{at}.email_sha256 must be the SHA-256 of the lowercased email address, as 64 "
                "hex characters"
            )
        author_sha256, author_note = digest.lower(), _note(author, at)
    secrets = _options(block.get("secrets"), f"{where}.secrets", {"note"})
    at = f"{where}.addresses"
    raw = block.get("addresses")
    if not own and isinstance(raw, Mapping) and "allow" in raw:
        raise ConfigurationError(f"{at}.allow is read from the user's own settings only")
    addresses = _options(raw, at, {"allow", "note"})
    allow = addresses.get("allow", [])
    if not isinstance(allow, list):
        raise ConfigurationError(f"{at}.allow must be a list")
    allowed_addresses: set[str] = set()
    allowed_domains: set[str] = set()
    for entry in allow:
        if isinstance(entry, str) and _ALLOWED_DOMAIN.fullmatch(entry):
            allowed_domains.add(entry[1:].lower())
        elif isinstance(entry, str) and _ADDRESS.fullmatch(entry):
            allowed_addresses.add(entry.lower())
        else:
            raise ConfigurationError(
                f"{at}.allow takes email addresses and @domain entries, got {entry!r}"
            )
    return RefusalRules(
        windows=tuple(_windows(block.get("command_windows"), f"{where}.command_windows")),
        author_sha256=author_sha256,
        author_note=author_note,
        secrets="secrets" in block,
        secrets_note=_note(secrets, f"{where}.secrets"),
        addresses="addresses" in block,
        allowed_addresses=frozenset(allowed_addresses),
        allowed_domains=frozenset(allowed_domains),
        addresses_note=_note(addresses, at),
    )


def _windows(value: object, where: str) -> Iterator[CommandWindow]:
    if value is None:
        return
    if not isinstance(value, list):
        raise ConfigurationError(f"{where} must be a list of windows")
    for index, item in enumerate(value):
        at = f"{where}[{index}]"
        window = _options(item, at, set(_WINDOW_KEYS))
        name = window.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ConfigurationError(f"{at}.name must be non-empty text")
        commands = window.get("commands")
        if not isinstance(commands, list) or not commands:
            raise ConfigurationError(f"{at}.commands must be a non-empty list of commands")
        parsed: list[tuple[str, ...]] = []
        for command in commands:
            try:
                words = shlex.split(command) if isinstance(command, str) else []
            except ValueError:
                words = []
            if not words:
                raise ConfigurationError(
                    f"{at}.commands holds a command that is empty or unreadable: {command!r}"
                )
            parsed.append((Path(words[0]).name, *words[1:]))
        days = window.get("days")
        if (
            not isinstance(days, list)
            or not days
            or not all(isinstance(day, str) and day.lower() in _DAYS for day in days)
        ):
            raise ConfigurationError(f"{at}.days must be a non-empty list of {list(_DAYS)}")
        start = _clock(window.get("start"), f"{at}.start")
        end = _clock(window.get("end"), f"{at}.end")
        if start >= end:
            raise ConfigurationError(
                f"{at}: start must be before end, so a window never crosses midnight; write "
                "two windows for that"
            )
        zone_name = window.get("timezone")
        try:
            zone = ZoneInfo(zone_name) if isinstance(zone_name, str) and zone_name else None
        except (ZoneInfoNotFoundError, ValueError):
            zone = None
        if zone is None:
            raise ConfigurationError(f"{at}.timezone must name a time zone, got {zone_name!r}")
        yield CommandWindow(
            name=name,
            commands=tuple(parsed),
            days=frozenset(_DAYS.index(day.lower()) for day in days),
            start=start,
            end=end,
            zone=zone,
            note=_note(window, at),
        )


def _clock(value: object, where: str) -> _dt.time:
    match = _CLOCK.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ConfigurationError(
            f'{where} must be a quoted 24-hour time such as "17:00" (YAML reads an unquoted '
            f"17:00 as the number 1020), got {value!r}"
        )
    return _dt.time(int(match.group(1)), int(match.group(2)))


def _message(rule: str, detail: str, note: str | None) -> str:
    message = f"refused by guards.{rule}: {detail}."
    return f"{message} {note}" if note else message


def _mask(value: str) -> str:
    return f"{value[:4]}…[{len(value)} chars]"
