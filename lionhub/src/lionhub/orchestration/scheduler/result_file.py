# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The result file a GitHub schedule with ``result_dir`` keeps for each pull request head it ran on.

The scheduler writes it after the run has ended, at
``<result_dir>/<owner>/<repo>/pr-<number>/<head>.md``: a header naming the repository, pull
request, head, run, status and whether the body was cut, then the action's standard output when
the run completed. A run that started and did not complete gets the header alone. The file is
replaced atomically, so a reader finds the previous file whole or the new one whole.
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lionhub.orchestration.schedule.validation import (
    is_absolute_result_dir,
    validate_github_repo,
)

__all__ = ("RESULT_CAP_BYTES", "ResultTarget", "read_result_status", "write_result_file")

# The most of an action's standard output a result file keeps: its last this many bytes.
RESULT_CAP_BYTES = 1024 * 1024

# How much of a result file is read to find its header: the header is a few short lines, and the
# body after it is the action's own output, which is never parsed.
_HEADER_READ_BYTES = 4096

# A pull request head as GitHub reports it: a SHA-1 or SHA-256 commit id, lowercase hex.
_HEAD_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


@dataclass(frozen=True, slots=True)
class ResultTarget:
    """The pull request head one run is about, and the file its result goes to."""

    path: Path
    repo: str
    pr_number: int
    head_sha: str

    @classmethod
    def build(cls, result_dir: Any, repo: Any, pr_number: Any, head_sha: Any) -> ResultTarget:
        """Check every part, then build the path from them.

        *repo* must be an ``owner/name`` pair of the forge's name characters, *pr_number* a
        positive integer and *head_sha* a lowercase hex commit id, so no part that reaches the
        path can hold a separator or name a parent directory. Raises ValueError otherwise.
        """
        if not is_absolute_result_dir(result_dir):
            raise ValueError(f"result_dir must be an absolute path, got {result_dir!r}")
        if not isinstance(repo, str):
            raise ValueError(f"repository must be an owner/name string, got {repo!r}")
        validate_github_repo(repo)
        if type(pr_number) is not int or pr_number < 1:
            raise ValueError(f"pull request number must be a positive integer, got {pr_number!r}")
        if not isinstance(head_sha, str) or not _HEAD_SHA.fullmatch(head_sha):
            raise ValueError(f"head {head_sha!r} is not a lowercase hex commit id")
        owner, name = repo.split("/")
        path = Path(result_dir, owner, name, f"pr-{pr_number}", f"{head_sha}.md")
        return cls(path=path, repo=repo, pr_number=pr_number, head_sha=head_sha)


def _render_result(
    target: ResultTarget,
    *,
    run_id: str,
    status: str,
    ended_at: float,
    output: bytes | None,
    total: int,
) -> str:
    """The text of a result file: the header, then the output when *status* is ``completed``.

    *output* is the end of the action's standard output and *total* the number of bytes it wrote
    in all. The body keeps the last :data:`RESULT_CAP_BYTES` of it, and ``truncated`` is true
    whenever the body is a tail and not the whole output.
    """
    body = output[-RESULT_CAP_BYTES:] if status == "completed" and output else b""
    truncated = bool(body) and total > len(body)
    ended = datetime.fromtimestamp(ended_at, tz=UTC).isoformat()
    header = (
        "---\n"
        f"repo: {target.repo}\n"
        f"pr: {target.pr_number}\n"
        f"head: {target.head_sha}\n"
        f"run_id: {run_id}\n"
        f"status: {status}\n"
        f"ended_at: {ended}\n"
        f"truncated: {'true' if truncated else 'false'}\n"
        "---\n"
    )
    if not body:
        return header
    return header + "\n" + body.decode("utf-8", errors="replace")


def read_result_status(path: Path) -> str | None:
    """The ``status`` named by the header of the result file at *path*, or None if there is none.

    Only the first ``---`` block is read, from the file's first few kilobytes; the body after it
    is the action's output and is never parsed. A file without that block, or without a status
    line inside it, reads as ``""``. Raises OSError for any failure to read other than the file
    being absent.
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(_HEADER_READ_BYTES)
    except FileNotFoundError:
        return None
    lines = head.decode("utf-8", errors="replace").split("\n")
    if lines[0] != "---":
        return ""
    for line in lines[1:]:
        if line == "---":
            break
        if line.startswith("status: "):
            return line[len("status: ") :]
    return ""


def write_result_file(
    target: ResultTarget,
    *,
    run_id: str,
    status: str,
    ended_at: float,
    output: bytes | None = None,
    total: int = 0,
) -> None:
    """Replace *target*'s file with the result of run *run_id*.

    The text goes to a temporary file in the same directory, is flushed to disk, and is then
    renamed over the old file, so a reader, or a crash at any point, leaves either the old file
    whole or the new one whole. A crash between the two leaves the temporary file, named
    ``.<head>.md.<random>.tmp``, beside it.
    """
    text = _render_result(
        target, run_id=run_id, status=status, ended_at=ended_at, output=output, total=total
    )
    directory = target.path.parent
    directory.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=f".{target.path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target.path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
