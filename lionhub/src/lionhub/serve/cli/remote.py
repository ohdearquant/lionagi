# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Implement `li remote`: run an agent leg on a leg-host Studio daemon on another machine.

A remote is named in ``~/.lionagi/remotes.yaml`` by its URL and the name of the
environment variable that holds its token. The token is never written to a file by this
command, never printed, and never sent anywhere but that remote. See
docs/guides/remote-legs.md.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import http.client
import ipaddress
import json
import math
import os
import re
import ssl
import stat
import sys
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Never

import yaml

from lionhub.orchestration._remote_names import KILL_ACTOR
from lionhub.orchestration._remote_names import REMOTE_ACTOR as _ACTOR
from lionhub.orchestration.console import _refused_inside_an_agent, log_error, warn
from lionhub.serve.cli import _remote_record as record
from lionhub.serve.cli.registration import CliDeclaration, auto_register
from lionhub.serve.cli.studio_client import STUDIO_TOKEN_ENV
from lionhub.state.reasons import RunReasons

__all__ = (
    "RemoteError",
    "add_remote_subparser",
    "kill_remote_row",
    "load_remote",
    "preview_remote_kill",
    "run_remote",
)

_REMOTE_NAME = re.compile(r"[a-z0-9_-]+")
_TOKEN_ENV_NAME = re.compile(r"LIONAGI_REMOTE_[A-Z0-9_]+")
# The characters a token may hold: visible ASCII, which a request header carries as it is. A
# control character would reach the header, and an error naming the header would print it.
_TOKEN_CHARS = re.compile(r"[\x21-\x7e]+")
_HEAD = re.compile(r"[0-9a-f]{40}")
_INVOCATION_ID = re.compile(r"[0-9a-f]{8,32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_LEG_PATH_PART = re.compile(r"[A-Za-z0-9._-]{1,255}")
_TERMINAL = frozenset({"completed", "failed", "cancelled", "timed_out"})
_TAILNET_NETS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)
_TIMEOUT_SECONDS = 30.0
# How long `li kill` and an interrupted `li remote run` wait for a cancelled run to end.
_CANCEL_WAIT_SECONDS = 60.0
# The shortest wait `li remote run --poll` takes between two status reads of the remote.
_MIN_POLL_SECONDS = 1.0


class RemoteError(Exception):
    """A remote leg could not be configured, reached, or run; the message says which.

    ``status`` is the HTTP status of a remote that answered 400 or above, and None when the
    remote was not reached or answered otherwise.
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Remote:
    """A configured remote: where it is and the variable its token is read from."""

    name: str
    scheme: str
    host: str
    port: int
    token_env: str
    token: str


def _remotes_file() -> Path:
    return Path.home() / ".lionagi" / "remotes.yaml"


def load_remote(name: str, path: Path | None = None) -> Remote:
    """Read remote *name* and its token, refusing a configuration that could leak the token."""
    path = path or _remotes_file()
    if not _REMOTE_NAME.fullmatch(name):
        raise RemoteError(f"remote name {name!r} must match [a-z0-9_-]+")
    if not path.is_file():
        raise RemoteError(f"no remotes are configured: {path} does not exist")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    entry = raw.get(name) if isinstance(raw, dict) else None
    if not isinstance(entry, dict) or set(entry) != {"url", "token_env"}:
        raise RemoteError(f"{path} has no remote {name!r} with exactly 'url' and 'token_env'")
    url = urllib.parse.urlsplit(str(entry["url"]))
    try:
        port = url.port
    except ValueError as exc:
        raise RemoteError(f"remote {name!r} has an unreadable URL port") from exc
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username
        or url.password
        or url.path not in ("", "/")
        or url.query
        or url.fragment
    ):
        raise RemoteError(
            f"remote {name!r} URL must be http(s)://host[:port] with no path, credentials or query"
        )
    token_env = str(entry["token_env"])
    if not _TOKEN_ENV_NAME.fullmatch(token_env):
        raise RemoteError(
            f"remote {name!r} token_env {token_env!r} must be named LIONAGI_REMOTE_<NAME>, "
            "the prefix lionagi keeps out of every agent's environment"
        )
    token = os.environ.get(token_env) or ""
    if not token:
        raise RemoteError(f"{token_env} is not set: the token for remote {name!r} is read from it")
    if not _TOKEN_CHARS.fullmatch(token):
        raise RemoteError(
            f"{token_env} holds a character outside visible ASCII: the token for remote "
            f"{name!r} may hold no space, control or non-ASCII character"
        )
    if token == os.environ.get(STUDIO_TOKEN_ENV):
        raise RemoteError(
            f"{token_env} holds the same token as {STUDIO_TOKEN_ENV}: a remote gets its own "
            "token, never this machine's Studio credential"
        )
    default_port = 443 if url.scheme == "https" else 80
    return Remote(name, url.scheme, url.hostname, port or default_port, token_env, token)


def _is_loopback_or_tailnet(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or any(ip in net for net in _TAILNET_NETS)


# A remote's own text loses these before it is printed or saved: control characters (terminal
# escape sequences among them), format characters such as bidi overrides, surrogates, and line
# and paragraph separators. Each is written as its escape, so the text stays readable.
_REMOTE_TEXT_ESCAPED = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_REMOTE_TEXT_MAX_CHARS = 500
_REDACTION = "[token]"


def _remote_text(remote: Remote, value: Any) -> str:
    """*value*, text *remote* sent, made safe to print and to save.

    The remote's token, should the text echo it, becomes ``[token]``; the text is cut to 500
    characters; and each control or format character is written as its escape (``\\x1b``).
    """
    text = value if isinstance(value, str) else str(value)
    text = text.replace(remote.token, _REDACTION)
    if len(text) > _REMOTE_TEXT_MAX_CHARS:
        text = text[:_REMOTE_TEXT_MAX_CHARS] + "..."
    return "".join(
        ch.encode("unicode_escape").decode("ascii")
        if unicodedata.category(ch) in _REMOTE_TEXT_ESCAPED
        else ch
        for ch in text
    )


def _connection(remote: Remote, timeout: float) -> http.client.HTTPConnection:
    if remote.scheme == "https":
        return http.client.HTTPSConnection(
            remote.host, remote.port, timeout=timeout, context=ssl.create_default_context()
        )
    return http.client.HTTPConnection(remote.host, remote.port, timeout=timeout)


def _call(
    remote: Remote,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    upload: Path | None = None,
    download: tuple[Path, str, int] | None = None,
    timeout: float = _TIMEOUT_SECONDS,
    connection: http.client.HTTPConnection | None = None,
) -> Any:
    """One request to *remote*, sent straight to it: no proxy, no redirect followed.

    Over plain http the address the socket actually reached must be loopback or a tailnet
    address before the token is written to it, and that address is the Host sent, the one
    name a leg host bound to it admits. *upload* sends that file's bytes as the body.
    *download* is ``(path, sha256, size)``: a successful body is written to a new file at
    *path*, and removed again unless it is exactly *size* bytes hashing to *sha256*.
    *timeout* bounds the connect and each read and write on the socket.
    A launch owns its input connection and closes it after the last input. A host that
    closes after its response gets a fresh connection and peer check on the next request.
    """
    conn = _connection(remote, timeout) if connection is None else connection
    try:
        try:
            if connection is None or conn.sock is None:
                conn.connect()
        except OSError as exc:
            raise RemoteError(f"cannot reach remote {remote.name!r}: {exc}") from exc
        accept = "application/octet-stream" if download is not None else "application/json"
        headers = {"Authorization": f"Bearer {remote.token}", "Accept": accept}
        if remote.scheme == "http":
            peer = conn.sock.getpeername()[0]
            if not _is_loopback_or_tailnet(peer):
                raise RemoteError(
                    f"remote {remote.name!r} answered from {peer}, which is neither loopback nor a "
                    "tailnet address; over plain http the token is sent only inside those"
                )
            authority = f"[{peer}]" if ":" in peer else peer
            headers["Host"] = f"{authority}:{remote.port}"
        if upload is not None:
            with upload.open("rb") as stream:
                headers["Content-Type"] = "application/octet-stream"
                headers["Content-Length"] = str(os.fstat(stream.fileno()).st_size)
                conn.request(method, path, body=stream, headers=headers)
        else:
            payload = None
            if body is not None:
                payload = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        status = response.status
        if download is not None and status == 200:
            _receive(remote, response, *download)
            return None
        raw = response.read()
    except (OSError, http.client.HTTPException) as exc:
        raise RemoteError(f"request to remote {remote.name!r} failed: {exc}") from exc
    finally:
        if connection is None:
            conn.close()
    if 300 <= status < 400:
        raise RemoteError(f"remote {remote.name!r} answered a redirect ({status}); not followed")
    if status == 401:
        raise RemoteError(
            f"remote {remote.name!r} refused the token in {remote.token_env}", status=status
        )
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = None
    if status >= 400:
        detail = (
            data.get("detail") if isinstance(data, dict) else raw[:500].decode(errors="replace")
        )
        raise RemoteError(
            f"remote {remote.name!r} answered HTTP {status}: {_remote_text(remote, detail)}",
            status=status,
        )
    return data


def _receive(
    remote: Remote, response: http.client.HTTPResponse, path: Path, digest: str, size: int
) -> None:
    """Write *response*'s body to a new file at *path*, kept only if it is the blob named."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    except FileExistsError:
        raise RemoteError(f"{path} already exists; it is not overwritten") from None
    hasher = hashlib.sha256()
    received = 0
    try:
        with os.fdopen(fd, "wb") as out:
            while chunk := response.read(1024 * 1024):
                received += len(chunk)
                if received > size:
                    break
                hasher.update(chunk)
                out.write(chunk)
        if received != size or hasher.hexdigest() != digest:
            raise RemoteError(
                f"remote {remote.name!r} sent a body that is not blob {digest} of {size} bytes"
            )
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        raise


def _invocation_id(value: str) -> str:
    if not _INVOCATION_ID.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not an invocation id")
    return value


def _head(value: str) -> str:
    if not _HEAD.fullmatch(value):
        raise argparse.ArgumentTypeError("--head must be a full 40-character lowercase hex commit")
    return value


def _leg_path(value: str) -> str:
    parts = value.split("/")
    if len(value) > 1024 or any(
        not _LEG_PATH_PART.fullmatch(part) or part in (".", "..") for part in parts
    ):
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a relative path of letters, digits, '.', '_' and '-' parts"
        )
    return value


def _account(value: str) -> str:
    if not value:
        raise argparse.ArgumentTypeError("--account must name an account")
    return value


def _poll_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--poll: {value!r} is not a number of seconds") from None
    if not math.isfinite(seconds) or seconds < _MIN_POLL_SECONDS:
        raise argparse.ArgumentTypeError(
            f"--poll must be at least {_MIN_POLL_SECONDS:g} second, not {value!r}"
        )
    return seconds


def _cancel_and_raise(remote: Remote, inv_id: str, reason: str) -> Never:
    """Ask the host to cancel *inv_id*, then raise with the outcome."""
    try:
        _call(remote, "POST", f"/api/invocations/{inv_id}/cancel")
    except RemoteError as exc:
        raise RemoteError(
            f"{reason}; cancelling launch {inv_id} failed, it may still run: {exc}"
        ) from None
    raise RemoteError(f"{reason}; launch {inv_id} cancelled")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _upload_input(
    remote: Remote, local: Path, path: str, caps: dict[str, Any], conn: http.client.HTTPConnection
) -> dict[str, str]:
    """Upload *local* unless the remote holds it already; return its launch entry."""
    try:
        st = local.stat()
    except OSError as exc:
        raise RemoteError(f"input {local}: {exc.strerror or exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise RemoteError(f"input {local} is not a regular file")
    cap = caps.get("max_blob_bytes")
    if isinstance(cap, int) and st.st_size > cap:
        raise RemoteError(
            f"input {local} is {st.st_size} bytes; remote {remote.name!r} takes at most {cap}"
        )
    digest = _sha256_file(local)
    held = _call(remote, "GET", f"/api/leg-blobs/{digest}/stat", connection=conn)
    if not (isinstance(held, dict) and held.get("present")):
        _call(remote, "PUT", f"/api/leg-blobs/{digest}", upload=local, connection=conn)
    return {"path": path, "sha256": digest}


def _launch(remote: Remote, args: argparse.Namespace) -> str:
    caps = _call(remote, "GET", "/api/launches/capabilities")
    if not (isinstance(caps, dict) and caps.get("leg_host") and caps.get("pinned_head")):
        raise RemoteError(f"remote {remote.name!r} is not a leg host; it would not pin the head")
    if args.account is not None and not caps.get("named_account"):
        # A host without the field would drop it and run the profile's own account.
        raise RemoteError(
            f"remote {remote.name!r} does not take a named account; it would run the profile's own"
        )
    named_inputs = getattr(args, "inputs", None) or []
    if named_inputs and not caps.get("inputs"):
        # A host without the field would drop it and run the leg without its files.
        raise RemoteError(f"remote {remote.name!r} does not take input files")
    outputs = list(getattr(args, "outputs", None) or [])
    if outputs and not caps.get("outputs"):
        # A host without the field would drop it and keep none of the files.
        raise RemoteError(f"remote {remote.name!r} does not keep output files")
    inputs = []
    if named_inputs:
        with contextlib.closing(_connection(remote, _TIMEOUT_SECONDS)) as conn:
            conn.blocksize = 64 * 1024
            for local, path in named_inputs:
                inputs.append(_upload_input(remote, Path(local), path, caps, conn))
    body = {
        "action_kind": "agent",
        "action_agent": args.agent,
        "action_prompt": args.prompt,
        "action_repo": args.repo,
        "action_head": args.head,
    }
    if args.account is not None:
        body["action_account"] = args.account
    if inputs:
        body["action_inputs"] = inputs
    if outputs:
        body["action_outputs"] = outputs
    started = _call(remote, "POST", "/api/launches/", body)
    inv_id = started.get("invocation_id") if isinstance(started, dict) else None
    if not isinstance(inv_id, str) or not _INVOCATION_ID.fullmatch(inv_id):
        raise RemoteError(f"remote {remote.name!r} returned no invocation id")
    if started.get("action_head") != args.head:
        _cancel_and_raise(
            remote, inv_id, f"remote {remote.name!r} did not confirm head {args.head}"
        )
    if args.account is not None and started.get("action_account") != args.account:
        _cancel_and_raise(
            remote, inv_id, f"remote {remote.name!r} did not confirm account {args.account!r}"
        )
    if inputs and started.get("action_inputs") != inputs:
        _cancel_and_raise(remote, inv_id, f"remote {remote.name!r} did not confirm the inputs")
    if outputs and started.get("action_outputs") != outputs:
        _cancel_and_raise(remote, inv_id, f"remote {remote.name!r} did not confirm the outputs")
    return inv_id


def _wait(remote: Remote, inv_id: str, poll: float) -> str:
    while True:
        row = _call(remote, "GET", f"/api/invocations/{inv_id}")
        status = row.get("status") if isinstance(row, dict) else None
        if status in _TERMINAL:
            return status
        time.sleep(poll)


def _wait_ended(remote: Remote, inv_id: str, poll: float, seconds: float) -> str | None:
    """Read *inv_id* until it ends or *seconds* pass; its terminal status, or None."""
    deadline = time.monotonic() + seconds
    while True:
        row = _call(remote, "GET", f"/api/invocations/{inv_id}")
        status = row.get("status") if isinstance(row, dict) else None
        if status in _TERMINAL:
            return status
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll)


def _fetch_outputs(remote: Remote, entries: Any, requested: list[str], out_dir: Path) -> bool:
    """Download each output the leg left into *out_dir*, checked by digest and size.

    Returns False when any requested path came back with no file, saying why on stderr.
    """
    by_path = (
        {entry.get("path"): entry for entry in entries if isinstance(entry, dict)}
        if isinstance(entries, list)
        else {}
    )
    complete = True
    for path in requested:
        entry = by_path.get(path)
        digest = entry.get("sha256") if entry else None
        size = entry.get("size") if entry else None
        if entry is None or entry.get("error"):
            reason = (
                _remote_text(remote, entry["error"]) if entry else "the remote kept no record of it"
            )
            print(f"output {path}: not kept: {reason}", file=sys.stderr)
            complete = False
            continue
        if not (isinstance(digest, str) and _DIGEST.fullmatch(digest)) or not (
            isinstance(size, int) and size >= 0
        ):
            print(f"output {path}: the remote's record of it is malformed", file=sys.stderr)
            complete = False
            continue
        dest = out_dir.joinpath(*path.split("/"))
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            _call(remote, "GET", f"/api/leg-blobs/{digest}", download=(dest, digest, size))
        except (OSError, RemoteError) as exc:
            print(f"output {path}: {exc}", file=sys.stderr)
            complete = False
            continue
        print(f"output {path}: {dest}", file=sys.stderr)
    return complete


def _print_result(remote: Remote, inv_id: str) -> int:
    return _show_result(remote, inv_id)[0]


def _show_result(remote: Remote, inv_id: str) -> tuple[int, dict[str, Any]]:
    stored = _call(remote, "GET", f"/api/launches/{inv_id}/result")
    if stored.get("result") is not None:
        sys.stdout.write(stored["result"])
        if not stored["result"].endswith("\n"):
            sys.stdout.write("\n")
    if stored.get("truncated"):
        print(f"note: the result of {inv_id} was cut to its last part", file=sys.stderr)
    status = stored.get("status")
    if status != "completed":
        print(f"remote leg {inv_id} ended {_remote_text(remote, status)}", file=sys.stderr)
        return 1, stored
    return 0, stored


def _open_row(rec: record.RemoteRecord, prompt: str) -> record.RemoteRecord:
    """Open the state database row of a started remote run; warn, never fail, if it cannot."""
    from lionagi.ln.concurrency import run_async

    try:
        return run_async(record.create_row(rec, prompt=prompt))
    except Exception as exc:
        warn(
            f"remote leg {rec.fields['remote_invocation_id']} has no row in the state database "
            f"({exc}): li kill cannot reach it, li remote cancel can"
        )
        return rec


async def _close_row(
    rec: record.RemoteRecord,
    status: str,
    *,
    reason_code: str | None,
    summary: str,
    outputs: Any,
    error: str | None,
) -> None:
    from lionhub.state.db import StateDB

    row = {"id": rec.invocation_id, "node_metadata": {"run_id": rec.run_id, **rec.fields}}
    async with StateDB() as db:
        await record.close_row(
            db,
            row,
            status,
            actor=_ACTOR,
            reason_code=reason_code,
            summary=summary,
            outputs=outputs,
            error=error,
        )


def _close(
    rec: record.RemoteRecord,
    status: str,
    *,
    reason_code: str | None = None,
    summary: str = "",
    outputs: Any = None,
    error: str | None = None,
) -> None:
    """Record that the run of *rec* ended *status*, in its row and in its run.json.

    A run with a row is closed through the row, which closes its run.json with the status the
    row ends up holding and leaves it open while the row holds no terminal status. The run.json
    is written here only for a run that has no row, or whose row close
    raised before it reached the run.json, so that it still carries *outputs* and *error*.
    """
    from lionagi.ln.concurrency import run_async

    if rec.invocation_id is not None:
        try:
            run_async(
                _close_row(
                    rec,
                    status,
                    reason_code=reason_code,
                    summary=summary,
                    outputs=outputs,
                    error=error,
                )
            )
            return
        except Exception as exc:
            warn(
                f"row {rec.invocation_id[:12]} was not closed ({exc}); the next li remote "
                f"command for {rec.fields['remote']} closes it"
            )
    try:
        record.close_manifest(rec.run_id, status, outputs=outputs, error=error)
    except (OSError, ValueError) as exc:
        warn(f"run {rec.run_id}: run.json was not closed ({exc})")


def _interrupted(remote: Remote, rec: record.RemoteRecord, poll: float) -> int:
    """Cancel the run of an interrupted `li remote run` and record how it ended."""
    inv_id = rec.fields["remote_invocation_id"]
    try:
        _call(remote, "POST", f"/api/invocations/{inv_id}/cancel")
    except RemoteError as exc:
        print(f"cancelling remote leg {inv_id} failed, it may still run: {exc}", file=sys.stderr)
        return 130
    print(f"cancelled remote leg {inv_id}", file=sys.stderr)
    try:
        status = _wait_ended(remote, inv_id, poll, _CANCEL_WAIT_SECONDS)
    except (RemoteError, KeyboardInterrupt):
        status = None
    if status is None:
        print(
            f"remote leg {inv_id} has not ended yet; its row closes when li remote next finds "
            "it ended",
            file=sys.stderr,
        )
        return 130
    reason = RunReasons.CANCELLED_SIGINT if status == "cancelled" else None
    _close(rec, status, reason_code=reason, summary=f"interrupted; the remote run ended {status}")
    return 130


def _cmd_run(remote: Remote, args: argparse.Namespace) -> int:
    if _refused_inside_an_agent():
        return 1
    _settle_orphans(remote)
    fields = {
        "remote": remote.name,
        "repo": args.repo,
        "head": args.head,
        "agent": args.agent,
        "account": args.account,
    }
    try:
        rec = record.start_run(fields)
    except (OSError, ValueError) as exc:
        raise RemoteError(
            f"the run could not be recorded on this machine, so none was started: {exc}"
        ) from exc
    try:
        inv_id = _launch(remote, args)
    except BaseException as exc:
        error = (str(exc) or type(exc).__name__).replace(remote.token, _REDACTION)
        _close(rec, "failed", error=error)
        raise
    try:
        record.note_manifest(rec.run_id, remote_invocation_id=inv_id)
    except (OSError, ValueError) as exc:
        warn(f"run {rec.run_id}: run.json does not name remote leg {inv_id} ({exc})")
    rec = dataclasses.replace(rec, fields={**rec.fields, "remote_invocation_id": inv_id})
    print(f"remote leg {inv_id} started on {remote.name} at {args.head}", file=sys.stderr)
    print(f"local run {rec.run_id}", file=sys.stderr)
    rec = _open_row(rec, args.prompt)
    try:
        status = _wait(remote, inv_id, args.poll)
    except KeyboardInterrupt:
        return _interrupted(remote, rec, args.poll)
    code, stored = _show_result(remote, inv_id)
    outputs = getattr(args, "outputs", None) or []
    if outputs:
        named_dir = getattr(args, "output_dir", None)
        out_dir = Path(named_dir) if named_dir else rec.artifact_root
        if not _fetch_outputs(remote, stored.get("outputs"), outputs, out_dir):
            code = code or 1
    _close(rec, status, outputs=stored.get("outputs"))
    return code


# How long the sweep of earlier runs goes on starting reads of the remote.
_SWEEP_SECONDS = 5.0


async def _settle_orphans_of(remote: Remote) -> list[str]:
    from lionhub.state.db import StateDB, state_db_known_absent

    if state_db_known_absent():
        return []
    deadline = time.monotonic() + _SWEEP_SECONDS
    notes: list[str] = []
    async with StateDB() as db:
        for row in await record.running_rows(db, remote.name):
            metadata = row["node_metadata"]
            remote_id = metadata.get("remote_invocation_id")
            if not (isinstance(remote_id, str) and _INVOCATION_ID.fullmatch(remote_id)):
                continue
            if record.caller_gone(metadata) is not True:
                continue
            left = deadline - time.monotonic()
            if left <= 0:
                break  # out of time: the rows not read are left for the next command
            try:
                found = _call(remote, "GET", f"/api/invocations/{remote_id}", timeout=left)
            except RemoteError as exc:
                if exc.status is None:
                    break  # not reached: the next row would not be either
                if exc.status == 404 and await record.close_row(
                    db,
                    row,
                    "failed",
                    actor=_ACTOR,
                    reason_code=RunReasons.FAILED_EXCEPTION,
                    summary=f"remote {remote.name!r} has no record of run {remote_id}",
                ):
                    notes.append(
                        f"remote leg {remote_id}: closed failed, {remote.name} has no record of it"
                    )
                continue
            status = found.get("status") if isinstance(found, dict) else None
            if status in _TERMINAL and await record.close_row(
                db,
                row,
                status,
                actor=_ACTOR,
                summary=f"remote run ended {status}; the li remote run that started it had exited",
            ):
                notes.append(
                    f"remote leg {remote_id}: closed {status}, as {remote.name} recorded it"
                )
    return notes


def _settle_orphans(remote: Remote) -> None:
    """Close this remote's rows whose `li remote run` has exited, from the remote's own record.

    A row whose caller is alive, or cannot be judged from here, is left to that caller. A
    remote run that is still going is left running; one the remote has no record of any
    more is closed failed. The remote run itself is never cancelled here. No read starts once
    ``_SWEEP_SECONDS`` have passed, and each read is given the time left as its timeout, which
    bounds the connection and each wait on the socket; the rows not read by then are left for
    the next command.
    """
    from lionagi.ln.concurrency import run_async

    try:
        notes = run_async(_settle_orphans_of(remote))
    except Exception as exc:
        warn(f"earlier runs on {remote.name!r} were not checked: {exc}")
        return
    for note in notes:
        print(note, file=sys.stderr)


def preview_remote_kill(row: dict[str, Any]) -> int:
    """Print what `li kill` would do to remote *row*, touching nothing."""
    metadata = row.get("node_metadata") if isinstance(row.get("node_metadata"), dict) else {}
    print(
        f"(dry-run) remote run {row['id'][:12]}: would ask remote {metadata.get('remote')!r} to "
        f"cancel {metadata.get('remote_invocation_id')}, then wait up to "
        f"{_CANCEL_WAIT_SECONDS:g}s for it to end; no process on this machine is signalled"
    )
    return 0


async def kill_remote_row(
    db: Any,
    row: dict[str, Any],
    *,
    user_reason: str = "",
    wait_seconds: float = _CANCEL_WAIT_SECONDS,
    poll: float = 2.0,
) -> int:
    """Stop the remote run of *row* for `li kill`, or refuse and leave the row running.

    The run is cancelled on its remote and the row is closed once the remote reports it
    ended. Without the remote's token, or with the remote unreachable, nothing is stopped
    and the command says so.
    """
    metadata = row.get("node_metadata") if isinstance(row.get("node_metadata"), dict) else {}
    name = metadata.get("remote")
    remote_id = metadata.get("remote_invocation_id")
    label = f"remote run {row['id'][:12]}"
    if not isinstance(name, str) or not (
        isinstance(remote_id, str) and _INVOCATION_ID.fullmatch(remote_id)
    ):
        log_error(f"{label} names no remote run, so it was not stopped")
        return 1
    try:
        remote = load_remote(name)
        _call(remote, "POST", f"/api/invocations/{remote_id}/cancel")
    except RemoteError as exc:
        log_error(f"{label} on {name!r} was not stopped: {exc}")
        return 1
    try:
        status = _wait_ended(remote, remote_id, poll, wait_seconds)
    except RemoteError as exc:
        log_error(f"{label}: cancel sent to {name!r}, but its status could not be read: {exc}")
        return 1
    if status is None:
        log_error(
            f"{label}: cancel sent to {name!r}, but {remote_id} had not ended after "
            f"{wait_seconds:g}s; the row stays running until it does"
        )
        return 1
    await record.close_row(
        db,
        row,
        status,
        actor=KILL_ACTOR,
        reason_code=RunReasons.CANCELLED_MANUAL_KILL if status == "cancelled" else None,
        summary=f"li kill: the remote run ended {status}. {user_reason}".strip(),
    )
    print(f"killed {label} on {name} (remote {remote_id} ended {status})")
    return 0


# status, output and cancel send the request asked for first; the sweep of earlier runs follows.


def _cmd_status(remote: Remote, args: argparse.Namespace) -> int:
    row = _call(remote, "GET", f"/api/invocations/{args.invocation_id}")
    print(json.dumps({k: row.get(k) for k in ("id", "status", "status_reason_summary")}))
    _settle_orphans(remote)
    return 0


def _cmd_output(remote: Remote, args: argparse.Namespace) -> int:
    code = _print_result(remote, args.invocation_id)
    _settle_orphans(remote)
    return code


def _cmd_cancel(remote: Remote, args: argparse.Namespace) -> int:
    _call(remote, "POST", f"/api/invocations/{args.invocation_id}/cancel")
    print(f"cancelling remote leg {args.invocation_id}", file=sys.stderr)
    _settle_orphans(remote)
    return 0


_ACTIONS = {"run": _cmd_run, "status": _cmd_status, "output": _cmd_output, "cancel": _cmd_cancel}


def add_remote_subparser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register `li remote`. Returns the `remote` parser."""
    remote = subparsers.add_parser(
        "remote",
        help="Run agent legs on a remote leg host.",
        description=(
            "Run agent legs on a remote leg host, named in ~/.lionagi/remotes.yaml. "
            "See docs/guides/remote-legs.md."
        ),
    )
    sub = remote.add_subparsers(dest="remote_action")
    sub.required = True
    run = sub.add_parser("run", help="Start a leg at a pinned head, wait, print its result.")
    run.add_argument("remote", help="Remote name from ~/.lionagi/remotes.yaml.")
    run.add_argument("-a", "--agent", required=True, help="Profile name on the leg host.")
    run.add_argument("--repo", required=True, help="Repository name the leg host serves.")
    run.add_argument("--head", required=True, type=_head, help="Full 40-hex commit to run at.")
    run.add_argument(
        "--account",
        default=None,
        type=_account,
        help="Subscription account on the leg host to run on instead of the profile's.",
    )
    run.add_argument(
        "--input",
        dest="inputs",
        nargs=2,
        action="append",
        metavar=("LOCAL", "PATH"),
        default=None,
        help=(
            "Hand the leg the file LOCAL, read-only at PATH in its worktree. The file is "
            "uploaded once by its SHA-256 and checked on arrival. Repeat for more files."
        ),
    )
    run.add_argument(
        "--output",
        dest="outputs",
        action="append",
        type=_leg_path,
        metavar="PATH",
        default=None,
        help=(
            "Bring back the file the leg leaves at PATH in its worktree. It is kept on the "
            "host once the leg's processes have all ended, then downloaded here and checked "
            "by its SHA-256. Repeat for more files."
        ),
    )
    run.add_argument(
        "--output-dir",
        default=None,
        metavar="DIR",
        help="Where --output files are written (default: the local run's artifacts directory).",
    )
    run.add_argument(
        "--poll",
        type=_poll_seconds,
        default=5.0,
        help="Seconds between status reads, at least 1.",
    )
    run.add_argument("prompt", help="The leg's prompt.")
    for action, text in (
        ("status", "Show a remote leg's status."),
        ("output", "Print a remote leg's result."),
        ("cancel", "Cancel a remote leg."),
    ):
        p = sub.add_parser(action, help=text)
        p.add_argument("remote", help="Remote name from ~/.lionagi/remotes.yaml.")
        p.add_argument("invocation_id", type=_invocation_id, help="The remote invocation id.")
    return remote


@auto_register(
    area="remote", cli=CliDeclaration(seed="remote", parser_factory=add_remote_subparser)
)
def run_remote(args: argparse.Namespace) -> int:
    try:
        remote = load_remote(args.remote)
        return _ACTIONS[args.remote_action](remote, args)
    except RemoteError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
