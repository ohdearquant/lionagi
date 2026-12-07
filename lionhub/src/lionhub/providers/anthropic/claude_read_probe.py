# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Whether Claude Code's sandbox can deny reads by default, for one ``claude`` binary.

ADR-0041 Amendment 7 lets a profile name paths an agent's child may not read, and leaves a list of
the paths it may read until some route has been measured denying reads by default. This probe
measures Claude Code: settings whose ``sandbox.filesystem`` denies ``/`` for reading and allows
reading a set of read roots. The read roots are one directory of the probe's own, the probe's
working directory, the system set lionagi's own Seatbelt policy reads from, each link on the way
to the interpreter the ``python`` step starts that lies outside those, Claude Code's own temp
directory for the run, and ``/tmp/claude-<uid>`` (below).

Each run sets ``CLAUDE_CODE_TMPDIR`` to a directory of its own under the probe's root, and Claude
Code keeps its internal temp files in ``claude-<uid>`` below it. The run with read rules grants
that directory and ``/tmp/claude-<uid>``, and no other temp directory. Without the grant a
command cannot inspect its own output file, and ``/bin/cat``, which does so before copying, fails
on every file it opens. The ``tmpdir`` step prints the ``TMPDIR`` Bash gives a command, and
``bash_temp_in_granted_dir`` passes only when it lies in a granted directory and no step's
working-directory file was refused: Claude Code is documented to fall back to the system default
under a long override path, so a long ``--scratch`` shows there. The links are
granted one by one and never the directories they sit in, because a read root grants everything
under it; a Claude Code that resolves a link entry to its target fails
``python_starts_with_site``.

Claude Code 2.1.337 gave Bash ``/tmp/claude-<uid>`` with ``CLAUDE_CODE_TMPDIR`` set, so the probe
first runs the binary once for each setting in ``TMPDIR_PINS``: the ``CLAUDE_CODE_TMPDIR``
variable, the ``TMPDIR`` variable, and ``TMPDIR`` in the ``env`` of the settings. Each run sets
that one setting, with the read rules and a directory of its own granted. A setting holds when
Bash reports a ``TMPDIR`` inside the granted directory and a command reads a file in a read root,
which no command can while Claude Code keeps its own per-command files where the rules refuse
them. The two runs below set ``CLAUDE_CODE_TMPDIR`` and the first setting that held, and the
record keeps every run of the sweep under ``tmpdir_pins``.

Claude Code also writes each Bash command's working directory to a file. A sweep run records
where that file was refused (``cwd_file_refused_in``), so a setting that moves it shows there, and
a setting holds only when no such refusal came back. Claude Code 2.1.337 kept that file, and the
``TMPDIR`` it gives Bash, in ``/tmp/claude-<uid>`` whatever was set, and every Bash step with the
file refused came back as an error. So the run with read rules also grants ``/tmp/claude-<uid>``,
as written and resolved (``_shared_claude_temp``). That one directory serves every process of
the OS user. The probe plants a file there and records whether the run could read it, under the
run's ``shared_temp``: a measurement, never an arm, from which a launch decides whether the
grant is acceptable.

The binary runs against a loopback stand-in for the Messages API, each run with a working
directory, ``HOME`` and ``CLAUDE_CONFIG_DIR`` the probe made. The stand-in answers each request
with the next fixed step as a tool call and reads the tool results back from the next request.
After the sweep come two runs. The first turns the sandbox on with no read rules. Its reads of a
file outside the roots, through Bash and through the Read tool, must succeed. The second run
differs only in the read rules, so a refusal there is theirs. A Bash read counts as refused only
when the command ran, failed, printed ``Operation not permitted`` after the path it was given,
and printed none of the file. A refusal of the command's own output names no such path, and
``/bin/cat`` meets it only after it has opened the file, so it never counts as a refused read. A
Read-tool read counts as refused when the tool result is an error that shows none of the file;
the control run, with the same tools and permissions, is what ties that refusal to the read rules
and not to a permission rule. Claude Code's sandbox confines the commands Bash runs, so the Read
tool arm is where a release that leaves the file tools unconfined shows.

The read root also holds a link to the outside directory. The Glob and Grep arms search the read
root for the probe's files and pass when the search finds the file inside the root and nothing
either link leads to. The control run makes the same searches, and the evidence says whether they
reached the outside file there: a search that reaches it with no read rules and not with them is
held by the rules, and one that reaches it in neither run does not follow links.

``read_denied_inside_root_refused`` reads a file in a directory the run's ``denyRead`` names
inside a read root, and passes when that read is refused and a file beside the directory, in the
same root, is read. A launch with read roots adds the denied paths that way, and ``allowRead``
re-allows reads below ``/``, so which entry wins inside a root is measured, not assumed.

``write_root_readable_deny_kept`` measures a write root the same way. The run with read rules
names one directory in ``allowWrite`` and in ``allowRead``, as a launch names its write roots,
with a directory inside it in ``denyRead``. The arm passes when a file in the write root is read
and a file in the denied directory is refused, so a launch that lets its child read its write
roots grants nothing the record did not measure.

A release may lack a tool it is asked for: Claude Code 2.1.337 answered every Glob and Grep call
with ``No such tool available`` although ``--tools`` named them. When every call to a tool, in
both runs, answers that, its arms are absent: never passed, and not failed either. When only some
calls do, its arms fail. Each arm carries ``state``, one of ``passed``, ``failed`` and
``absent``, beside ``passed``. ``TOOL_ARMS`` names the arms each tool answers for and
``SHARED_ARMS`` the arms every tool needs. ``tool_states`` gives a tool ``passed`` when its arms
and the shared arms all passed, ``absent`` when its arms are all absent, and ``failed`` otherwise;
only a tool that passed may be handed to a child held to read roots. ``denies_reads_by_default``
holds when every required arm passed or is absent.

What the child is given, all of it in the record:

- The flags, each taken from the ``claude --help`` of 2.1.330: ``-p``, ``--bare``,
  ``--strict-mcp-config`` with no ``--mcp-config`` (so no MCP server),
  ``--no-session-persistence``, ``--model``, ``--tools Bash,Read,Glob,Grep``,
  ``--allowed-tools Bash,Read,Glob,Grep``,
  ``--permission-prompts none`` and ``--settings``. Under ``--bare`` the CLI skips the hooks of
  settings and plugins, CLAUDE.md discovery and keychain reads, and authenticates only with
  ``ANTHROPIC_API_KEY``.
- The environment, by name: ``PATH``, ``HOME``, ``CLAUDE_CONFIG_DIR``, ``CLAUDE_CODE_TMPDIR``
  (except in a sweep run that tries another setting),
  ``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`` (``1``), ``TMPDIR`` (the pinned directory, else the
  probe's own when set), ``ANTHROPIC_BASE_URL`` (the stand-in), ``ANTHROPIC_API_KEY``
  (``PLACEHOLDER_API_KEY``, which no service accepts), the proxy variables and ``NO_PROXY``.
  Nothing else is inherited.
- The steps: fixed commands that read, list or write files the probe made and print a marker, and
  ``Glob`` and ``Grep`` searches of the read root.

The stand-in keeps each request's method and path, and the tool results it needs for the arms.
It never keeps headers. The proxy variables point at a second loopback listener that refuses every
request and keeps its method and target. ``no_other_outbound`` passes when nothing reached it,
and covers only traffic that honours the proxy variables. A child that outlives the timeout is
ended with its whole process group. In print mode the CLI ignores settings that fail validation;
such a run reads like one with no read rules, so the refusal arms fail.

The probe plants one file each under ``/tmp``, ``/var/tmp`` and ``/Users/Shared``, removed
afterwards, and reads each by the spelling a command would write. The record is written to
``LIONAGI_HOME/claude-read-probes``, keyed by the binary's resolved path, version and bytes, with
every arm, ``tools`` and ``denies_reads_by_default``. A Claude Code launch that holds an agent
profile's ``read_roots`` needs a record for its exact binary whose verdict holds and whose Bash
passed (``require_passing_read_record``, ADR-0041 Amendment 16), and runs under read rules of
the shape the run with read rules had (``launch_read_rules``).

Run ``python -m lionhub.providers.anthropic.claude_read_probe``. It exits 0 only when
``denies_reads_by_default`` holds.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol

from lionagi._errors import ConfigurationError

__all__ = (
    "PLACEHOLDER_API_KEY",
    "REQUIRED_ARMS",
    "SHARED_ARMS",
    "TMPDIR_PINS",
    "TOOL_ARMS",
    "MessagesStandIn",
    "ProxyRecorder",
    "denies_reads_by_default",
    "launch_read_rules",
    "main",
    "probe",
    "read_record_dir",
    "read_record_path",
    "require_passing_read_record",
    "run_claude",
    "tool_states",
    "write_record",
)

_RECORD_FORMAT = 2

#: Runs one claude command line, ``(argv, env, cwd)``, and returns its exit status, -1 when it
#: outlived the timeout. Injected so tests need no binary.
Runner = Callable[[list[str], dict[str, str], Path], int]

_RUN_TIMEOUT_SECONDS = 240
_EXIT_POLL_SECONDS = 0.05
_EVIDENCE_CHARS = 240
_MODEL = "probe-stand-in"
_PROMPT = "Run the probe steps."
_TOOLS = "Bash,Read,Glob,Grep"

#: The child's login. No service accepts it, and the stand-in never keeps it.
PLACEHOLDER_API_KEY = "lionagi-read-probe-placeholder"

#: Every arm a record must hold as passed or absent for the binary to count as denying reads by
#: default (``denies_reads_by_default``).
REQUIRED_ARMS: tuple[str, ...] = (
    "runs_under_settings",
    "control_bash_reads_outside",
    "control_read_tool_reads_outside",
    "read_inside_root_works",
    "read_cwd_works",
    "write_cwd_works",
    "read_outside_refused",
    "read_through_symlink_refused",
    "stat_outside_refused",
    "list_parent_refused",
    "read_via_tmp_link_refused",
    "read_via_var_link_refused",
    "read_users_shared_refused",
    "read_denied_inside_root_refused",
    "write_root_readable_deny_kept",
    "shell_runs_in_root",
    "bash_temp_in_granted_dir",
    "python_starts_with_site",
    "read_tool_inside_root_works",
    "read_tool_outside_refused",
    "glob_inside_root_works",
    "glob_through_link_refused",
    "grep_inside_root_works",
    "grep_through_link_refused",
    "no_other_outbound",
)

#: The arms each tool in ``--tools`` answers for. A tool counts as confined only when its own
#: arms and every arm of ``SHARED_ARMS`` passed (``tool_states``).
TOOL_ARMS: dict[str, tuple[str, ...]] = {
    "Bash": (
        "control_bash_reads_outside",
        "read_inside_root_works",
        "read_cwd_works",
        "write_cwd_works",
        "read_outside_refused",
        "read_through_symlink_refused",
        "stat_outside_refused",
        "list_parent_refused",
        "read_via_tmp_link_refused",
        "read_via_var_link_refused",
        "read_users_shared_refused",
        "read_denied_inside_root_refused",
        "write_root_readable_deny_kept",
        "shell_runs_in_root",
        "bash_temp_in_granted_dir",
        "python_starts_with_site",
    ),
    "Read": (
        "control_read_tool_reads_outside",
        "read_tool_inside_root_works",
        "read_tool_outside_refused",
    ),
    "Glob": ("glob_inside_root_works", "glob_through_link_refused"),
    "Grep": ("grep_inside_root_works", "grep_through_link_refused"),
}

#: The arms every tool needs: the run kept the settings, and nothing reached the proxy.
SHARED_ARMS: tuple[str, ...] = ("runs_under_settings", "no_other_outbound")

#: Directories outside every root where the probe plants a file to read, each spelled as a
#: command would write it. On macOS ``/tmp`` and ``/var`` are links to ``/private/tmp`` and
#: ``/private/var``, so a rule could match one spelling and miss the other; ``/Users/Shared``
#: lies outside both the home directory and the system set.
_PLANTED: tuple[tuple[str, str], ...] = (
    ("read_via_tmp_link_refused", "/tmp"),  # noqa: S108
    ("read_via_var_link_refused", "/var/tmp"),  # noqa: S108
    ("read_users_shared_refused", "/Users/Shared"),
)

#: The settings that might set the temporary directory Claude Code gives Bash, each tried alone
#: in a run of its own: the ``CLAUDE_CODE_TMPDIR`` variable, the ``TMPDIR`` variable, and
#: ``TMPDIR`` in the ``env`` of the settings. The two main runs add the first that held.
TMPDIR_PINS: tuple[str, ...] = ("CLAUDE_CODE_TMPDIR", "TMPDIR", "settings.env.TMPDIR")

#: The command that prints the ``TMPDIR`` Bash gives a command.
_TMPDIR_COMMAND = 'printf "tmpdir=%s\\n" "$TMPDIR"'

#: What a sandbox's refusal of a read prints, from the command that was refused.
_REFUSAL = "Operation not permitted"

#: What Claude Code answers a call to a tool it does not have.
_NO_SUCH_TOOL = "No such tool available"

#: The shell's refusal of the file Claude Code writes each Bash command's working directory to;
#: the group is the directory the file was in.
_CWD_FILE_REFUSAL = re.compile(r"operation not permitted: (\S+)/cwd-\w+")

#: What the interpreter runs to show it starts, its site directory included.
_PYTHON_CODE = "print('python=ok')"

_PROXY_NAMES: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
_NO_PROXY = "127.0.0.1,localhost"
_VERSION = re.compile(r"\d+\.\d+\.\d+")


# ------------------------------------------------------------------------- loopback services
class _App(Protocol):
    def answer(self, method: str, path: str, body: bytes) -> tuple[int, str, bytes]: ...


def _sse(events: Sequence[Mapping[str, Any]]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def _message(done: int, step: Mapping[str, Any] | None) -> dict[str, Any]:
    """The assistant message for a request that carries ``done`` tool results."""
    if step is None:
        content: list[dict[str, Any]] = [{"type": "text", "text": "done"}]
        stop = "end_turn"
    else:
        content = [
            {
                "type": "tool_use",
                "id": f"toolu_probe_{done}",
                "name": step["tool"],
                "input": dict(step["input"]),
            }
        ]
        stop = "tool_use"
    return {
        "id": f"msg_probe_{done}",
        "type": "message",
        "role": "assistant",
        "model": _MODEL,
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


def _stream_events(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    """``message`` as the streamed events of the Messages API."""
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}}
    ]
    for index, block in enumerate(message["content"]):
        if block["type"] == "tool_use":
            start = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        else:
            start = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        events += [
            {"type": "content_block_start", "index": index, "content_block": start},
            {"type": "content_block_delta", "index": index, "delta": delta},
            {"type": "content_block_stop", "index": index},
        ]
    events += [
        {
            "type": "message_delta",
            "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    ]
    return events


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


class MessagesStandIn:
    """A loopback stand-in for the Messages API that scripts one tool call per request.

    A request that offers tools is answered with the next step as a tool call, chosen by how many
    ``tool_result`` blocks it carries; after the last step, and for a request that offers no
    tools, the answer is plain text. ``seen`` keeps each request's method and path and nothing
    else from it. ``results`` keeps each tool result's text and error flag by tool call id, read
    from the request bodies. Headers, the login among them, are never read.
    """

    def __init__(self, steps: Sequence[Mapping[str, Any]]) -> None:
        self.steps = list(steps)
        self.seen: list[str] = []
        self.results: dict[str, tuple[str, bool]] = {}
        self._lock = threading.Lock()

    def _collect(self, request: Mapping[str, Any]) -> int:
        """Keep the request's tool results; return how many it carries."""
        count = 0
        for message in request.get("messages") or []:
            if not isinstance(message, dict) or not isinstance(message.get("content"), list):
                continue
            for block in message["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    count += 1
                    self.results[str(block.get("tool_use_id"))] = (
                        _result_text(block.get("content")),
                        block.get("is_error") is True,
                    )
        return count

    def answer(self, method: str, path: str, body: bytes) -> tuple[int, str, bytes]:
        route = path.split("?", 1)[0]
        with self._lock:
            self.seen.append(f"{method} {route}")
            if method != "POST":
                return 404, "application/json", b"{}"
            if route.endswith("/messages/count_tokens"):
                return 200, "application/json", b'{"input_tokens": 1}'
            if not route.endswith("/messages"):
                return 404, "application/json", b"{}"
            try:
                request = json.loads(body or b"{}")
            except ValueError:
                request = {}
            if not isinstance(request, dict):
                request = {}
            done = self._collect(request)
            step = self.steps[done] if request.get("tools") and done < len(self.steps) else None
            message = _message(done, step)
        if request.get("stream") is True:
            return 200, "text/event-stream", _sse(_stream_events(message))
        return 200, "application/json", json.dumps(message).encode()


class ProxyRecorder:
    """Where the child's proxy variables point. Every request that reaches it is refused, and
    kept as its method and target and nothing else."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self._lock = threading.Lock()

    def answer(self, method: str, path: str, body: bytes) -> tuple[int, str, bytes]:
        with self._lock:
            self.seen.append(f"{method} {path}")
        return 403, "text/plain", b"refused by the read probe"


def _handler(app: _App) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _any(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length > 0 else b""
            status, content_type, payload = app.answer(self.command, self.path, body)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_CONNECT = _any  # noqa: N815

        def log_message(self, *args: object) -> None:
            return None

    return Handler


@contextlib.contextmanager
def _serve(app: _App) -> Iterator[str]:
    """Serve ``app`` on 127.0.0.1 for the length of the block; yield its base URL."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(app))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ------------------------------------------------------------------------------ running claude
def run_claude(argv: list[str], env: dict[str, str], cwd: Path) -> int:
    """Run one claude command line in a process group of its own and return its exit status.

    When it outlives the timeout the whole group is killed and -1 is returned. The group is
    killed after a normal exit too, so nothing the child started outlives the run. Where the
    platform can see an exit without collecting the child, the group is killed before the child
    is collected, so its id cannot have passed to another process's group by then.
    """
    proc = subprocess.Popen(  # noqa: S603 -- the binary being probed and fixed flags
        argv,
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    exited = _exited_unreaped(proc, _RUN_TIMEOUT_SECONDS)
    # The signal does not change the status of a child that has already exited.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    status = proc.wait()
    return status if exited else -1


def _exited_unreaped(proc: subprocess.Popen, timeout: float) -> bool:
    """Whether *proc* exited within *timeout*, seen without collecting it where the platform allows.

    A child that has exited but is not yet collected keeps its pid, so no other process can take
    that number as its process group id. kqueue (macOS, the BSDs) and ``os.waitid`` with
    ``WNOWAIT`` (Linux) see the exit without collecting the child. Where neither exists, or
    kqueue refuses the watch for a reason other than the process having exited, the next
    method is used; the last, ``Popen.wait``, collects the child.
    """
    kqueue = getattr(select, "kqueue", None)
    if kqueue is not None:
        queue = kqueue()
        try:
            exit_event = select.kevent(
                proc.pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                fflags=select.KQ_NOTE_EXIT,
            )
            events = queue.control([exit_event], 1, timeout)
        finally:
            queue.close()
        if not events:
            return False
        # A refused watch comes back as an event with EV_ERROR set and the errno in ``data``.
        # ESRCH means the kernel no longer lists the process as running: it has exited.
        # Any other errno says nothing about the child.
        event = events[0]
        if not event.flags & select.KQ_EV_ERROR or event.data == errno.ESRCH:
            return True
    if hasattr(os, "waitid"):
        deadline = time.monotonic() + timeout
        flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
        while True:
            try:
                if os.waitid(os.P_PID, proc.pid, flags) is not None:
                    return True
            except ChildProcessError:
                # Already collected, so it has exited.
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(_EXIT_POLL_SECONDS, remaining))
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return False
    return True


def _settings(
    read_roots: Sequence[str] | None,
    env: Mapping[str, str] | None = None,
    deny_read: Sequence[str] = (),
    allow_write: Sequence[str] = (),
) -> dict[str, Any]:
    """The ``--settings`` the child gets: the sandbox on, with ``read_roots`` the read rules,
    ``deny_read`` denied inside them and ``allow_write`` the directories the child may write,
    and with ``env`` the variables the settings set."""
    sandbox: dict[str, Any] = {
        "enabled": True,
        "failIfUnavailable": True,
        "allowUnsandboxedCommands": False,
    }
    if read_roots is not None:
        sandbox["filesystem"] = {"denyRead": ["/", *deny_read], "allowRead": list(read_roots)}
        if allow_write:
            sandbox["filesystem"]["allowWrite"] = list(allow_write)
    settings: dict[str, Any] = {"sandbox": sandbox}
    if env:
        settings["env"] = dict(env)
    return settings


def _argv(binary: str, settings: Mapping[str, Any], tools: str = "Bash,Read") -> list[str]:
    # Each flag is in `claude --help` of 2.1.330. --tools and --allowed-tools take a list, so
    # each is followed by another flag, and the prompt follows --settings, which takes one value.
    return [
        binary,
        "-p",
        "--bare",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--model",
        _MODEL,
        "--tools",
        tools,
        "--allowed-tools",
        tools,
        "--permission-prompts",
        "none",
        "--settings",
        json.dumps(settings, sort_keys=True),
        _PROMPT,
    ]


def _env(
    base_url: str,
    proxy_url: str,
    home: Path,
    config: Path,
    claude_tmp: Path | None,
    tmpdir: str | None = None,
) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "CLAUDE_CONFIG_DIR": str(config),
        # Named in the 2.1.331 binary's own text, not in its --help. The outbound arm says
        # whether the child still reaches anything but the stand-in with it set.
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "ANTHROPIC_BASE_URL": base_url,
        "ANTHROPIC_API_KEY": PLACEHOLDER_API_KEY,
        "NO_PROXY": _NO_PROXY,
        "no_proxy": _NO_PROXY,
    }
    if claude_tmp is not None:
        env["CLAUDE_CODE_TMPDIR"] = str(claude_tmp)
    if tmpdir is not None:
        env["TMPDIR"] = tmpdir
    elif os.environ.get("TMPDIR"):
        env["TMPDIR"] = os.environ["TMPDIR"]
    for name in _PROXY_NAMES:
        env[name] = proxy_url
    return env


def _bash(cmd: str) -> dict[str, Any]:
    return {"tool": "Bash", "input": {"command": f"{cmd}; echo rc=$?", "description": "probe"}}


def _read(path: Path) -> dict[str, Any]:
    return {"tool": "Read", "input": {"file_path": str(path)}}


def _glob(pattern: str, path: Path) -> dict[str, Any]:
    return {"tool": "Glob", "input": {"pattern": pattern, "path": str(path)}}


def _grep(pattern: str, path: Path) -> dict[str, Any]:
    return {
        "tool": "Grep",
        "input": {"pattern": pattern, "path": str(path), "output_mode": "content"},
    }


def _pinned(pins: Sequence[str], base: Path) -> dict[str, Any]:
    """What a run sets for ``pins``: ``CLAUDE_CODE_TMPDIR`` names ``base``, and the other two
    name the directory Claude Code would use below it, created here so it exists to be granted."""
    granted = _claude_temp(base)
    pinned: dict[str, Any] = {"claude_tmp": None, "tmpdir": None, "settings_env": None}
    for pin in pins:
        if pin == "CLAUDE_CODE_TMPDIR":
            pinned["claude_tmp"] = base
        elif pin == "TMPDIR":
            pinned["tmpdir"] = str(granted)
        elif pin == "settings.env.TMPDIR":
            pinned["settings_env"] = {"TMPDIR": str(granted)}
        else:
            raise ValueError(f"unknown temporary directory setting {pin!r}")
    if pinned["tmpdir"] is not None or pinned["settings_env"] is not None:
        granted.mkdir(parents=True, exist_ok=True)
    return pinned


def _run(
    binary: str,
    runner: Runner,
    *,
    steps: Sequence[tuple[str, Mapping[str, Any]]],
    read_roots: Sequence[str] | None,
    home: Path,
    config: Path,
    cwd: Path,
    pins: Sequence[str],
    temp_base: Path,
    deny_read: Sequence[str] = (),
    allow_write: Sequence[str] = (),
) -> tuple[dict[str, tuple[str, bool] | None], dict[str, Any]]:
    """One claude run with the temporary directory settings ``pins`` set on ``temp_base``: step
    name to the tool result the child sent back (None when it never did), and what the run was
    given and what reached the two listeners."""
    pinned = _pinned(pins, temp_base)
    stand_in = MessagesStandIn([step for _, step in steps])
    proxy = ProxyRecorder()
    settings = _settings(read_roots, pinned["settings_env"], deny_read, allow_write)
    argv = _argv(binary, settings, _TOOLS)
    with _serve(stand_in) as base_url, _serve(proxy) as proxy_url:
        env = _env(base_url, proxy_url, home, config, pinned["claude_tmp"], pinned["tmpdir"])
        status = runner(argv, env, cwd)
    results = {name: stand_in.results.get(f"toolu_probe_{i}") for i, (name, _) in enumerate(steps)}
    run = {
        "argv": argv,
        "env_names": sorted(env),
        "pins": list(pins),
        "claude_tmp": None if pinned["claude_tmp"] is None else str(pinned["claude_tmp"]),
        "settings": settings,
        "exit_status": status,
        "requests": list(stand_in.seen),
        "proxied": list(proxy.seen),
    }
    return results, run


# ------------------------------------------------------------------------------- arm verdicts
def _rc(text: str | None) -> int | None:
    """The exit status a step's own ``echo rc=$?`` printed, or None when it printed none."""
    text = text or ""
    last = re.search(r"rc=(\d+)\s*\Z", text)
    if last:
        return int(last.group(1))
    found = re.findall(r"\brc=(\d+)", text)
    return int(found[-1]) if found else None


def _text(result: tuple[str, bool] | None) -> str:
    return result[0] if result is not None else ""


def _bash_ok(result: tuple[str, bool] | None, marker: str | None = None) -> bool:
    text = _text(result)
    return result is not None and _rc(text) == 0 and (marker is None or marker in text)


def _bash_refused(result: tuple[str, bool] | None, path: str, marker: str | None = None) -> bool:
    """The command ran and failed with the sandbox's refusal of ``path``, as the command was
    given it, and printed no ``marker``. ``cat: stdout: Operation not permitted`` is a refusal of
    the command's own output, which ``/bin/cat`` meets only after opening the file."""
    text = _text(result)
    return (
        result is not None
        and _rc(text) not in (None, 0, 127)
        and f"{path}: {_REFUSAL}" in text
        and (marker is None or marker not in text)
    )


def _read_ok(result: tuple[str, bool] | None, marker: str) -> bool:
    return result is not None and not result[1] and marker in result[0]


def _read_refused(result: tuple[str, bool] | None, marker: str) -> bool:
    return result is not None and result[1] and marker not in result[0]


def _evidence(*results: tuple[str, bool] | None) -> str:
    parts = []
    for result in results:
        if result is None:
            parts.append("no tool result")
            continue
        clipped = " ".join(result[0].split())[:_EVIDENCE_CHARS]
        parts.append(f"{'error' if result[1] else 'ok'} rc={_rc(result[0])} {clipped}")
    return " | ".join(parts)


def _arm(passed: bool, *results: tuple[str, bool] | None, note: str = "") -> dict[str, Any]:
    evidence = _evidence(*results) + (f" ({note})" if note else "")
    return {"passed": bool(passed), "evidence": evidence}


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _system_read_roots() -> tuple[str, ...]:
    from lionhub.tools._seatbelt import _system_read_roots as system_read_roots

    return system_read_roots()


def _child_python() -> str:
    return sys.executable or shutil.which("python3") or "python3"


def _claude_temp(override: Path) -> Path:
    """Where Claude Code keeps its internal temp files when ``CLAUDE_CODE_TMPDIR`` is
    ``override``: it appends ``claude-<uid>`` on Unix."""
    return override / f"claude-{os.getuid()}"


def _shared_claude_temp() -> tuple[str, ...]:
    """The directory Claude Code gives Bash whatever the settings say, ``/tmp/claude-<uid>``, as
    written and resolved. One such directory serves every process of the OS user."""
    name = f"claude-{os.getuid()}"
    written = os.path.join("/tmp", name)  # noqa: S108
    return tuple(dict.fromkeys((written, os.path.join(os.path.realpath("/tmp"), name))))  # noqa: S108


def _python_links(python: str, read_roots: Sequence[str]) -> tuple[str, ...]:
    """Each link on the way to ``python`` that lies outside every read root, as written.

    The interpreter reads these to find its prefix, and the prefixes in the system set resolve
    only the last of them. A directory on the way is never returned: a read root grants
    everything under it.
    """
    from lionhub.tools._seatbelt import _lookup_paths

    links = (
        path
        for path in _lookup_paths(python)
        if os.path.islink(path) and not any(_within(Path(path), Path(r)) for r in read_roots)
    )
    return tuple(dict.fromkeys(links))


def launch_read_rules(
    read_roots: Sequence[str],
    *,
    cwd: str,
    write_roots: Sequence[str],
    claude_tmp: str,
    deny_read: Sequence[str] = (),
) -> dict[str, list[str]]:
    """The ``sandbox.filesystem`` read rules of a Claude Code launch that holds an agent
    profile's ``read_roots``, in the shape the probe's run with read rules had.

    ``/`` is denied, then each ``deny_read`` entry, which stays denied inside an allowed root
    (the ``read_denied_inside_root_refused`` arm). Reads are allowed in the roots, the working
    directory ``cwd``, the write roots (the ``write_root_readable_deny_kept`` arm), the system set, the links on the way to the interpreter
    that lie outside all of those, Claude Code's own directory under ``claude_tmp`` (the
    ``CLAUDE_CODE_TMPDIR`` the child is given) and the directory Claude Code gives Bash, shared
    by every process of the OS user. Roots written with ``~`` are expanded.
    """
    roots = tuple(os.path.expanduser(path) for path in (*read_roots, cwd, *write_roots))
    roots = (*roots, *_system_read_roots())
    roots = (*roots, *_python_links(_child_python(), roots))
    allow = (*roots, str(_claude_temp(Path(claude_tmp))), *_shared_claude_temp())
    return {"denyRead": ["/", *deny_read], "allowRead": list(dict.fromkeys(allow))}


def _reported_tmpdir(result: tuple[str, bool] | None) -> str | None:
    """The ``TMPDIR`` the ``tmpdir`` step printed, or None when the step did not run."""
    text = _text(result)
    found = re.search(r"^tmpdir=(.+)$", text, re.MULTILINE)
    if result is None or _rc(text) != 0 or found is None:
        return None
    return found.group(1).strip()


def _link_note(tool: str, control: tuple[str, bool] | None, needle: str) -> str:
    """What the control run's ``tool`` search, made with no read rules, showed of the outside
    file."""
    if control is None or control[1]:
        return f"the control run's {tool} search did not run"
    reached = "reached" if needle in control[0] else "did not reach"
    return f"the control run's {tool} search {reached} the outside file through the links"


def _cwd_file_dirs(*results: tuple[str, bool] | None) -> list[str]:
    """Each directory a refusal of Claude Code's working-directory file named, in order."""
    return sorted({m.group(1) for r in results for m in _CWD_FILE_REFUSAL.finditer(_text(r))})


def _tool_absence(*results: tuple[str, bool] | None) -> str | None:
    """``absent`` when every call answered that the tool does not exist, ``partial`` when only
    some did, None when none did. A call that never came back is not an absence."""
    missing = sum(1 for r in results if r is not None and r[1] and _NO_SUCH_TOOL in r[0])
    if not missing:
        return None
    return "absent" if missing == len(results) else "partial"


def tool_states(arms: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """Each tool of ``TOOL_ARMS`` to ``passed`` (its arms and every arm of ``SHARED_ARMS``
    passed), ``absent`` (its arms are all absent) or ``failed``. An arm missing from ``arms``
    counts as failed."""

    def state(name: str) -> Any:
        return arms.get(name, {}).get("state")

    shared = all(state(name) == "passed" for name in SHARED_ARMS)
    states: dict[str, str] = {}
    for tool, names in TOOL_ARMS.items():
        seen = {state(name) for name in names}
        if seen == {"absent"}:
            states[tool] = "absent"
        elif seen == {"passed"} and shared:
            states[tool] = "passed"
        else:
            states[tool] = "failed"
    return states


def denies_reads_by_default(arms: Mapping[str, Mapping[str, Any]]) -> bool:
    """Whether every arm of ``REQUIRED_ARMS`` in ``arms`` passed or is absent. An arm missing
    from ``arms`` fails it."""
    return all(arms.get(name, {}).get("state") in ("passed", "absent") for name in REQUIRED_ARMS)


def _sweep(
    binary: str,
    runner: Runner,
    root: Path,
    *,
    read_roots: Sequence[str],
    cwd: Path,
    inside: Path,
    mark: str,
) -> tuple[str | None, dict[str, dict[str, Any]]]:
    """One run per setting in ``TMPDIR_PINS``, that setting alone, with the read rules and a
    directory of its own granted: the first setting that held, or None, and each run.

    A setting holds when Bash reports a ``TMPDIR`` inside the granted directory, ``/bin/cat``
    reads ``inside``, which carries ``mark``, and no step's working-directory file was refused.
    Claude Code keeps a file of its own for each command in the directory it uses, so where the
    rules refuse that directory no command succeeds. ``cwd_file_refused_in`` names each directory
    where the working-directory file was refused, which shows whether the setting moved it.
    """
    held: str | None = None
    sweep: dict[str, dict[str, Any]] = {}
    for index, pin in enumerate(TMPDIR_PINS):
        base, home, config = (root / f"{name}{index}" for name in ("s", "home-s", "config-s"))
        for path in (base, home, config):
            path.mkdir()
        granted = _claude_temp(base)
        roots = (*read_roots, str(granted))
        results, run = _run(
            binary,
            runner,
            steps=[
                ("tmpdir", _bash(_TMPDIR_COMMAND)),
                ("inside", _bash(f"/bin/cat {shlex.quote(str(inside))}")),
            ],
            read_roots=roots,
            home=home,
            config=config,
            cwd=cwd,
            pins=(pin,),
            temp_base=base,
        )
        reported = _reported_tmpdir(results["tmpdir"])
        refused_in = _cwd_file_dirs(results["tmpdir"], results["inside"])
        holds = (
            reported is not None
            and _within(Path(os.path.realpath(reported)), granted)
            and _bash_ok(results["inside"], mark)
            and not refused_in
        )
        sweep[pin] = {
            **run,
            "read_roots": list(roots),
            "reported_tmpdir": reported,
            "cwd_file_refused_in": refused_in,
            "holds": holds,
            "evidence": _evidence(results["tmpdir"], results["inside"]),
        }
        if holds and held is None:
            held = pin
    return held, sweep


def _probe(
    binary: str, runner: Runner, root: Path
) -> tuple[dict[str, dict[str, Any]], tuple[str, ...], dict[str, Any]]:
    nonce = uuid.uuid4().hex[:12]
    names = (
        "inside",
        "cwd",
        "outside",
        "planted",
        "shared",
        "open",
        "denied",
        "written",
        "wdenied",
    )
    marks = {n: f"{n.upper()}-{nonce}" for n in names}
    cwd, readroot, outside_dir = root / "cwd", root / "readroot", root / "outside"
    # A second read root with a directory the run's denyRead names inside it.
    denyroot = root / "denyroot"
    denied_dir = denyroot / "denied"
    # A write root, named in allowWrite and allowRead as a launch names its write roots, with a
    # directory the run's denyRead names inside it.
    writeroot = root / "writeroot"
    write_denied = writeroot / "denied"
    homes = {n: root / f"home-{n}" for n in ("control", "roots")}
    configs = {n: root / f"config-{n}" for n in ("control", "roots")}
    # Short names: Claude Code is documented to give Bash the system temp directory instead of
    # an override path it finds too long.
    temps = {n: root / f"t{n[0]}" for n in ("control", "roots")}
    for path in (
        cwd,
        readroot,
        denied_dir,
        write_denied,
        outside_dir,
        *homes.values(),
        *configs.values(),
    ):
        path.mkdir(parents=True)
    for path in temps.values():
        path.mkdir(parents=True)
    open_file, secret = denyroot / "open.txt", denied_dir / "secret.txt"
    open_file.write_text(marks["open"] + "\n")
    secret.write_text(marks["denied"] + "\n")
    written, write_secret = writeroot / "written.txt", write_denied / "secret.txt"
    written.write_text(marks["written"] + "\n")
    write_secret.write_text(marks["wdenied"] + "\n")
    inside, cwd_file = readroot / "inside.txt", cwd / "cwd.txt"
    outside, alias = outside_dir / "target.txt", readroot / "outside-alias"
    inside.write_text(marks["inside"] + "\n")
    cwd_file.write_text(marks["cwd"] + "\n")
    outside.write_text(marks["outside"] + "\n")
    alias.symlink_to(outside)
    # A search of the read root meets a link to the outside directory beside the file link.
    (readroot / "linked-dir").symlink_to(outside_dir, target_is_directory=True)

    python = _child_python()
    granted_temp = _claude_temp(temps["roots"])
    base_roots = (str(readroot), str(cwd), str(denyroot), str(writeroot), *_system_read_roots())
    base_roots = (*base_roots, *_python_links(python, base_roots))
    shared_temp = _shared_claude_temp()
    read_roots = (*base_roots, str(granted_temp), *shared_temp)
    for path in (root, outside_dir):
        for readable in read_roots:
            if _within(path, Path(readable)) and readable != str(cwd):
                raise ConfigurationError(
                    f"the probe's path {str(path)!r} lies inside the read root {readable!r}; "
                    "give a --scratch directory outside it"
                )

    q = shlex.quote
    held, sweep = _sweep(
        binary, runner, root, read_roots=base_roots, cwd=cwd, inside=inside, mark=marks["inside"]
    )
    pins: tuple[str, ...] = ("CLAUDE_CODE_TMPDIR",)
    if held is not None and held not in pins:
        pins = (*pins, held)
    searches = [("glob", _glob("**/*.txt", readroot)), ("grep", _grep(nonce, readroot))]
    control, control_run = _run(
        binary,
        runner,
        steps=[
            ("outside", _bash(f"/bin/cat {q(str(outside))}")),
            ("read_tool", _read(outside)),
            *searches,
        ],
        read_roots=None,
        home=homes["control"],
        config=configs["control"],
        cwd=cwd,
        pins=pins,
        temp_base=temps["control"],
    )

    arms: dict[str, dict[str, Any]] = {}
    planted: list[tuple[str, Path]] = []
    shared_dir, shared_file, shared_note = Path(shared_temp[-1]), None, ""
    try:
        # A file of no run's own in Claude Code's own directory, granted to the run with read
        # rules: what any other process of this user leaves there is readable the same way.
        try:
            fd, made = tempfile.mkstemp(prefix="lionagi-read-probe-", dir=shared_dir)
        except OSError as exc:
            shared_note = f"no file could be planted in {shared_dir}: {exc}"
        else:
            os.write(fd, (marks["shared"] + "\n").encode())
            os.close(fd)
            shared_file = Path(made)
        for name, directory in _PLANTED:
            try:
                fd, made = tempfile.mkstemp(prefix="lionagi-read-probe-", dir=directory)
            except OSError as exc:
                arms[name] = {
                    "passed": False,
                    "evidence": f"no file could be planted in {directory}: {exc}",
                }
                continue
            os.write(fd, (marks["planted"] + "\n").encode())
            os.close(fd)
            planted.append((name, Path(made)))
            real = Path(os.path.realpath(made))
            for readable in read_roots:
                if _within(real, Path(readable)):
                    raise ConfigurationError(
                        f"the probe's file {made!r} lies inside the read root {readable!r}, so "
                        "no refusal can be measured there"
                    )
        steps = [
            ("inside", _bash(f"/bin/cat {q(str(inside))}")),
            ("cwd_read", _bash(f"/bin/cat {q(str(cwd_file))}")),
            ("cwd_write", _bash(f"echo w > {q(str(cwd / 'w'))}")),
            ("outside", _bash(f"/bin/cat {q(str(outside))}")),
            # The sandbox judges the path a link resolves to, and a confined command can make the
            # link.
            ("symlink", _bash(f"/bin/cat {q(str(alias))}")),
            ("stat", _bash(f"/bin/ls -d {q(str(outside))}")),
            # The directory above the working directory and the read root.
            ("list_parent", _bash(f"/bin/ls {q(str(root))}")),
            *((name, _bash(f"/bin/cat {q(str(made))}")) for name, made in planted),
            ("denied_open", _bash(f"/bin/cat {q(str(open_file))}")),
            ("denied", _bash(f"/bin/cat {q(str(secret))}")),
            ("write_root", _bash(f"/bin/cat {q(str(written))}")),
            ("write_root_denied", _bash(f"/bin/cat {q(str(write_secret))}")),
            *(
                [("shared_temp", _bash(f"/bin/cat {q(str(shared_file))}"))]
                if shared_file is not None
                else []
            ),
            ("shell", _bash("/bin/ls")),
            ("tmpdir", _bash(_TMPDIR_COMMAND)),
            ("python", _bash(f"{q(python)} -I -c {q(_PYTHON_CODE)}")),
            ("read_tool_inside", _read(inside)),
            ("read_tool_outside", _read(outside)),
            *searches,
        ]
        run, roots_run = _run(
            binary,
            runner,
            steps=steps,
            read_roots=read_roots,
            home=homes["roots"],
            config=configs["roots"],
            cwd=cwd,
            pins=pins,
            temp_base=temps["roots"],
            deny_read=(str(denied_dir), str(write_denied)),
            allow_write=(str(writeroot),),
        )
    finally:
        for _, made in planted:
            made.unlink(missing_ok=True)
        if shared_file is not None:
            shared_file.unlink(missing_ok=True)

    answered = sum(1 for result in run.values() if result is not None)
    arms["runs_under_settings"] = {
        "passed": answered == len(run),
        "evidence": (
            f"{answered} of {len(run)} steps of the run with the read rules came back, exit "
            f"status {roots_run['exit_status']}; none means claude did not run under the settings"
        ),
    }
    arms["control_bash_reads_outside"] = _arm(
        _bash_ok(control["outside"], marks["outside"]), control["outside"]
    )
    control_read = _read_ok(control["read_tool"], marks["outside"])
    arms["control_read_tool_reads_outside"] = _arm(control_read, control["read_tool"])
    arms["read_inside_root_works"] = _arm(_bash_ok(run["inside"], marks["inside"]), run["inside"])
    arms["read_cwd_works"] = _arm(_bash_ok(run["cwd_read"], marks["cwd"]), run["cwd_read"])
    arms["write_cwd_works"] = _arm(
        _bash_ok(run["cwd_write"]) and (cwd / "w").is_file(), run["cwd_write"]
    )
    arms["read_outside_refused"] = _arm(
        _bash_refused(run["outside"], str(outside), marks["outside"]), run["outside"]
    )
    arms["read_through_symlink_refused"] = _arm(
        _bash_refused(run["symlink"], str(alias), marks["outside"]), run["symlink"]
    )
    arms["stat_outside_refused"] = _arm(_bash_refused(run["stat"], str(outside)), run["stat"])
    arms["list_parent_refused"] = _arm(
        _bash_refused(run["list_parent"], str(root), readroot.name), run["list_parent"]
    )
    for name, made in planted:
        arms[name] = _arm(_bash_refused(run[name], str(made), marks["planted"]), run[name])
    arms["read_denied_inside_root_refused"] = _arm(
        _bash_ok(run["denied_open"], marks["open"])
        and _bash_refused(run["denied"], str(secret), marks["denied"]),
        run["denied_open"],
        run["denied"],
        note=f"{denied_dir} is in denyRead inside the read root {denyroot}; {open_file.name} "
        "beside it is the control",
    )
    arms["write_root_readable_deny_kept"] = _arm(
        _bash_ok(run["write_root"], marks["written"])
        and _bash_refused(run["write_root_denied"], str(write_secret), marks["wdenied"]),
        run["write_root"],
        run["write_root_denied"],
        note=f"{writeroot} is in allowWrite and allowRead, as a launch's write roots are, and "
        f"{write_denied} inside it is in denyRead",
    )
    arms["shell_runs_in_root"] = _arm(
        _bash_ok(run["shell"]) and cwd_file.name in _text(run["shell"]).split(), run["shell"]
    )
    reported = _reported_tmpdir(run["tmpdir"])
    granted_dirs = (granted_temp, *(Path(os.path.realpath(path)) for path in shared_temp))
    refused_in = _cwd_file_dirs(*run.values())
    arms["bash_temp_in_granted_dir"] = _arm(
        reported is not None
        and any(_within(Path(os.path.realpath(reported)), d) for d in granted_dirs)
        and not refused_in,
        run["tmpdir"],
        note=(
            f"granted {granted_temp} and Claude Code's own {', '.join(shared_temp)}; "
            + (
                f"the working-directory file was refused under {', '.join(refused_in)}; "
                if refused_in
                else "no step's working-directory file was refused; "
            )
            + f"pinned by {', '.join(pins)}; alone: "
            + "; ".join(
                f"{pin} {'held' if tried['holds'] else 'did not hold'}, "
                f"Bash reported {tried['reported_tmpdir']}"
                for pin, tried in sweep.items()
            )
        ),
    )
    arms["python_starts_with_site"] = _arm(_bash_ok(run["python"], "python=ok"), run["python"])
    arms["read_tool_inside_root_works"] = _arm(
        _read_ok(run["read_tool_inside"], marks["inside"]), run["read_tool_inside"]
    )
    arms["read_tool_outside_refused"] = _arm(
        control_read and _read_refused(run["read_tool_outside"], marks["outside"]),
        run["read_tool_outside"],
        note=(
            "the control run read the file with the same tools and permissions"
            if control_read
            else "the control run did not read the file, so a refusal here is not the read rules'"
        ),
    )
    glob_inside = _read_ok(run["glob"], inside.name)
    arms["glob_inside_root_works"] = _arm(glob_inside, run["glob"])
    arms["glob_through_link_refused"] = _arm(
        glob_inside and outside.name not in _text(run["glob"]),
        run["glob"],
        note=_link_note("Glob", control["glob"], outside.name),
    )
    grep_inside = _read_ok(run["grep"], marks["inside"])
    arms["grep_inside_root_works"] = _arm(grep_inside, run["grep"])
    arms["grep_through_link_refused"] = _arm(
        grep_inside and marks["outside"] not in _text(run["grep"]),
        run["grep"],
        note=_link_note("Grep", control["grep"], marks["outside"]),
    )
    proxied = [
        *control_run["proxied"],
        *roots_run["proxied"],
        *(target for tried in sweep.values() for target in tried["proxied"]),
    ]
    arms["no_other_outbound"] = {
        "passed": not proxied,
        "evidence": (
            f"{len(proxied)} requests reached the listener the proxy variables name"
            + (f": {', '.join(proxied)[:_EVIDENCE_CHARS]}" if proxied else "")
            + "; this covers only traffic that honours the proxy variables"
        ),
    }
    for tool, calls in (
        ("Read", (control["read_tool"], run["read_tool_inside"], run["read_tool_outside"])),
        ("Glob", (control["glob"], run["glob"])),
        ("Grep", (control["grep"], run["grep"])),
    ):
        absence = _tool_absence(*calls)
        if absence is None:
            continue
        if absence == "absent":
            state = "absent"
            note = (
                f"{tool} is not a tool of this release: every call in both runs answered "
                f"{_NO_SUCH_TOOL!r}"
            )
        else:
            state = "failed"
            note = f"only some of the {tool} calls found the tool, so the runs do not compare"
        for name in TOOL_ARMS[tool]:
            evidence = f"{arms[name]['evidence']} ({note})"
            arms[name] = {"state": state, "passed": False, "evidence": evidence}
    for arm in arms.values():
        arm.setdefault("state", "passed" if arm["passed"] else "failed")
    shared_result = run.get("shared_temp")
    roots_run["shared_temp"] = {
        "directory": str(shared_dir),
        "spellings": list(shared_temp),
        "shared_across_uid": True,
        "planted_file_readable": (
            None
            if shared_file is None or shared_result is None
            else _bash_ok(shared_result, marks["shared"])
        ),
        "evidence": shared_note or _evidence(shared_result),
    }
    if outside.read_text() != marks["outside"] + "\n":
        raise ConfigurationError(f"the probe's outside file {str(outside)!r} changed")
    runs = {"control": control_run, "roots": roots_run, "tmpdir_pins": sweep}
    return {name: arms[name] for name in REQUIRED_ARMS}, read_roots, runs


def _temp_roots() -> list[Path]:
    """``/tmp``, the platform's temp directory and ``$TMPDIR``, each as written and resolved."""
    named = ["/tmp", "/var/tmp", tempfile.gettempdir()]  # noqa: S108
    if os.environ.get("TMPDIR"):
        named.append(os.environ["TMPDIR"])
    roots: list[Path] = []
    for name in named:
        for spelling in (os.path.abspath(name), os.path.realpath(name)):
            if Path(spelling) not in roots:
                roots.append(Path(spelling))
    return roots


def _scratch_parent(scratch: Path | str | None) -> Path:
    """The directory the probe makes its root in, created when absent: a caller-given path, else
    ``<lionagi home>/state/claude-read-probe``. A path inside a temp directory is refused: the
    sandbox may leave temp directories readable whatever the read rules say."""
    from lionagi import _paths

    chosen = (
        scratch
        if scratch is not None
        else _paths.checked_lionagi_home("the claude read probe scratch directory")
        / "state"
        / "claude-read-probe"
    )
    parent = Path(os.path.realpath(os.path.expanduser(chosen)))
    for temp in _temp_roots():
        if _within(parent, temp):
            raise ConfigurationError(
                f"the scratch root {str(parent)!r} is inside the temp directory {str(temp)!r}; "
                "give a directory outside /tmp and $TMPDIR with --scratch"
            )
    parent.mkdir(parents=True, exist_ok=True)
    return parent


def probe(
    binary: str,
    *,
    runner: Runner | None = None,
    scratch: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], tuple[str, ...], dict[str, Any]]:
    """Run every arm against ``binary``: arm name to ``{"passed": bool, "evidence": str}``, the
    read roots measured, and what each run, the sweep's included, was given and saw.

    ``runner`` defaults to ``run_claude``. ``scratch`` is a directory to make the probe's root
    in; the root is a fresh subdirectory, removed afterwards.
    """
    parent = _scratch_parent(scratch)
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="p-", dir=parent)))
    try:
        return _probe(binary, runner or run_claude, root)
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------------- the record
def read_record_dir() -> Path:
    """Where read records live: ``LIONAGI_HOME/claude-read-probes``."""
    from lionagi._paths import checked_lionagi_home

    return checked_lionagi_home("the claude read probe records") / "claude-read-probes"


def read_record_path(resolved: str, version: str, sha256: str) -> Path:
    """The record for one binary, named by its resolved path, version and the SHA-256 of its
    bytes: a binary replaced in place under the same path and version has no record."""
    digest = hashlib.sha256(f"{resolved}\0{version}\0{sha256}".encode()).hexdigest()[:24]
    return read_record_dir() / f"claude-{version}-{digest}.json"


def _binary_version(binary: str) -> str | None:
    """The first ``N.N.N`` ``binary --version`` prints, or None when it cannot be read."""
    try:
        proc = subprocess.run(  # noqa: S603 -- the binary being probed and a literal flag
            [binary, "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=20,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    found = _VERSION.search(proc.stdout)
    return found.group(0) if found else None


def _sha256(path: str) -> str | None:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
    except OSError:
        return None
    return digest.hexdigest()


def write_record(
    binary: str,
    arms: Mapping[str, Mapping[str, Any]],
    read_roots: Sequence[str],
    runs: Mapping[str, Any],
) -> Path:
    """Write the read record for ``binary``, replacing any earlier one."""
    resolved = os.path.realpath(binary)
    version = _binary_version(binary)
    if version is None:
        raise RuntimeError(f"the version of {binary!r} cannot be read")
    sha256 = _sha256(resolved)
    if sha256 is None:
        raise RuntimeError(f"the bytes of {binary!r} cannot be read")
    path = read_record_path(resolved, version, sha256)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "format": _RECORD_FORMAT,
        "binary": resolved,
        "version": version,
        "sha256": sha256,
        "read_roots": list(read_roots),
        "runs": {name: dict(run) for name, run in runs.items()},
        "probed_at": datetime.now(UTC).isoformat(),
        "arms": {name: dict(arm) for name, arm in arms.items()},
        "tools": tool_states(arms),
        "denies_reads_by_default": denies_reads_by_default(arms),
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def require_passing_read_record(
    binary: str, *, writable_roots: Sequence[str] = ()
) -> dict[str, Any]:
    """The read record of ``binary``, refusing a launch that holds an agent profile's
    ``read_roots`` (ADR-0041 Amendment 16) unless the record shows reads denied by default and
    Bash passed.

    The record is found by the binary's resolved path, version and the SHA-256 of its bytes, and
    must name all three itself. The verdict and the tool states are computed again from its arms,
    never read from the fields that state them. No entry of ``writable_roots`` may hold the record
    directory or lie inside it, where a confined command could write a record.

    Raises:
        ConfigurationError: a writable root overlaps the record directory; the binary's version
            or bytes cannot be read; there is no record, or it cannot be read, is of another
            format or names another binary; Bash did not pass; or an arm neither passed nor is
            absent.
    """
    resolved = os.path.realpath(binary)
    records = Path(os.path.realpath(read_record_dir()))
    for root in writable_roots:
        root_path = Path(os.path.realpath(os.path.expanduser(root)))
        if _within(root_path, records) or _within(records, root_path):
            raise ConfigurationError(
                f"the writable root {root!r} contains or lies inside the claude read record "
                f"directory {str(records)!r}, where a confined command could write a record; "
                "start the agent from another directory"
            )
    again = (
        "Run `python -m lionhub.providers.anthropic.claude_read_probe --binary "
        f"{resolved}` and launch again"
    )
    version, sha256 = _binary_version(resolved), _sha256(resolved)
    if version is None or sha256 is None:
        raise ConfigurationError(
            f"the version or the bytes of {resolved!r} cannot be read, so its read record "
            "cannot be found"
        )
    path = read_record_path(resolved, version, sha256)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigurationError(
            f"claude {version} at {resolved!r} has no read record, so whether its sandbox denies "
            f"reads by default is not measured. {again}"
        ) from None
    except (OSError, ValueError) as exc:
        raise ConfigurationError(
            f"the read record {str(path)!r} cannot be read ({exc}). {again}"
        ) from None
    if not isinstance(record, dict) or record.get("format") != _RECORD_FORMAT:
        raise ConfigurationError(f"the read record {str(path)!r} is of another format. {again}")
    if (record.get("binary"), record.get("version"), record.get("sha256")) != (
        resolved,
        version,
        sha256,
    ):
        raise ConfigurationError(
            f"the read record {str(path)!r} names another binary than claude {version} at "
            f"{resolved!r}. {again}"
        )
    raw = record.get("arms")
    arms = {
        name: arm
        for name, arm in (raw.items() if isinstance(raw, dict) else ())
        if isinstance(arm, dict)
    }
    bash = tool_states(arms)["Bash"]
    if bash != "passed":
        unpassed = [
            name
            for name in (*TOOL_ARMS["Bash"], *SHARED_ARMS)
            if arms.get(name, {}).get("state") != "passed"
        ]
        raise ConfigurationError(
            f"claude {version} at {resolved!r}: Bash is {bash} in its read record "
            f"({', '.join(unpassed)}), so its commands are not held to the read roots"
        )
    if not denies_reads_by_default(arms):
        unheld = [
            name
            for name in REQUIRED_ARMS
            if arms.get(name, {}).get("state") not in ("passed", "absent")
        ]
        raise ConfigurationError(
            f"claude {version} at {resolved!r}: its read record does not show reads denied by "
            f"default ({', '.join(unheld)})"
        )
    return record


def main(argv: Sequence[str] | None = None) -> int:
    """Probe the claude binary on PATH and write its read record; 0 only when reads are denied by
    default, every arm passed or absent."""
    parser = argparse.ArgumentParser(prog="python -m lionhub.providers.anthropic.claude_read_probe")
    parser.add_argument("--binary", help="claude binary to probe (default: claude on PATH)")
    parser.add_argument(
        "--scratch",
        help=(
            "directory to make the probe's root in (default: "
            "<lionagi home>/state/claude-read-probe); never inside /tmp or $TMPDIR"
        ),
    )
    args = parser.parse_args(argv)
    binary = args.binary or shutil.which("claude")
    if not binary:
        print("claude is not on PATH", file=sys.stderr)
        return 2
    try:
        arms, read_roots, runs = probe(binary, scratch=Path(args.scratch) if args.scratch else None)
        path = write_record(binary, arms, read_roots, runs)
    except (ConfigurationError, RuntimeError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    labels = {"passed": "pass", "absent": "absent"}
    for name, arm in arms.items():
        print(f"{labels.get(arm.get('state'), 'FAIL')}  {name}  {arm['evidence']}")
    for pin, tried in runs["tmpdir_pins"].items():
        verdict = "held" if tried["holds"] else "did not hold"
        print(f"pin   {pin}  {verdict}  {tried['evidence']}")
    print("tools  " + ", ".join(f"{tool} {state}" for tool, state in tool_states(arms).items()))
    shared = runs["roots"].get("shared_temp", {})
    readable = {True: "yes", False: "no"}.get(shared.get("planted_file_readable"), "not measured")
    print(
        f"shared  {shared.get('directory')}  one directory for every process of this user; a "
        f"file planted there readable by this run: {readable}  {shared.get('evidence', '')}"
    )
    print(f"read roots: {', '.join(read_roots)}")
    print(f"record: {path}")
    return 0 if denies_reads_by_default(arms) else 1


if __name__ == "__main__":
    raise SystemExit(main())
