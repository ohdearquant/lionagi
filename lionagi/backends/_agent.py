"""What the command-line programs that answer for a model have in common, Claude Code and Codex: the prompt they
are given, what a session of theirs holds of the view, and the check of a release before it is started."""

from __future__ import annotations

import os
import re
import uuid
from collections import Counter
from dataclasses import dataclass

from pydantic import BaseModel

from lionagi.backends.mcp_server import ToolServer
from lionagi.runtime.actor import Actor, Message, Profile, Run, RunRequest

__all__ = (
    "CHECK_S",
    "CHECK_SERVER",
    "DIAGNOSTIC_CHARS",
    "REPLY",
    "Held",
    "Point",
    "Step",
    "beyond",
    "check_server",
    "clipped",
    "identity",
    "named",
    "new",
    "plain",
    "prefix",
    "prompt",
    "refuse_images",
    "transcript",
)

CHECK_S = 120.0  # how long a program has to answer the check of a release
CHECK_SERVER = "lionagi"
DIAGNOSTIC_CHARS = (
    4096  # the most characters of a call's error, stream, stderr or note `calls` keeps
)
REPLY = "\x00reply"  # a point's entry for the model's reply: no record entry is named so

Held = tuple[tuple[str | None, int, int], ...]


@dataclass
class Point:
    """A point a session can be resumed from: what one call left. Each call forks the session it
    resumes, so every earlier point stays on disk as it was and resumable."""

    id: str
    # (entry name, hash, characters) of each message it holds, in order; a reply is (REPLY, hash, chars)
    content: tuple[tuple[str | None, int, int], ...]
    chars: int  # the characters it holds: every prompt sent and every reply
    prompt: int  # the characters its call's prompt stood in
    count: int | None  # that prompt's count, as the CLI reported it
    envelope: dict  # the call's envelope: the CLI's running totals follow the fork chain
    read: float  # when the provider last read or wrote its prefix: that call's first request, else its reply


@dataclass
class Step:
    """What a call does: open the session, go on from the current point, go on from an earlier point
    (`fork`), or start over from the whole view (`full`); with what it sends and what it expects."""

    kind: str
    base: Point | None
    sends: list[Message]
    prompt: str
    frees: int  # characters starting over takes off every later prompt (negative: it adds them)
    tokens: int | None


class _Listed(BaseModel):
    """Does nothing. Never call it."""

    __spec_name__ = "release_check"


def check_server() -> ToolServer:
    """A turn's server that offers one tool, for the check of a program."""
    actor = Actor(f"release-check-{uuid.uuid4().hex}")
    actor.handler(_Listed, effect="pure")(lambda req, ctx: "nothing was done")
    profile = actor.check(Profile("check", specs=frozenset({"release_check"})))
    run = Run(actor, profile, RunRequest())
    run.turn = 1
    actor.runs[run.id] = run
    return ToolServer(actor, run.id, run.turn, name=CHECK_SERVER)


def identity(cli: str, error: type[RuntimeError]) -> tuple[str, tuple[int, ...]]:
    """The file `cli` names with every link followed, and what tells it from a file put in its
    place: its device, inode, size and times. A program that is gone is refused."""
    path = os.path.realpath(cli)
    try:
        st = os.stat(path)
    except OSError as e:
        raise error(f"the program {cli} is gone ({path}): {e.strerror or e}") from None
    return path, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def clipped(text: str) -> str:
    """A failed call's diagnostic text as `calls` keeps it: whole within `DIAGNOSTIC_CHARS`, else
    its head and its tail (where a CLI's reason usually is) around a line counting the characters
    left out, the whole no longer than the cap. The error raised keeps all of it."""
    if len(text) <= DIAGNOSTIC_CHARS:
        return text
    room = DIAGNOSTIC_CHARS - len(
        f"\n[{len(text)} characters omitted]\n"
    )  # the mark at its longest
    head = room // 2
    return (
        text[:head]
        + f"\n[{len(text) - room} characters omitted]\n"
        + text[len(text) - room + head :]
    )


def new(messages: list[Message], held: Held) -> list[Message]:
    """What the session lacks: the model's replies it has, and a stand-in (a placeholder, a summary)
    stands for what it holds or a restart already sent."""
    have = {(n, h) for n, h, _ in held}
    return [
        m
        for m in messages
        if m.role != "assistant" and not m.folded and (m.name, hash(m.content)) not in have
    ]


def prefix(held: Held, view: list[Message]) -> int | None:
    """How many of the view's messages a point holds as they are, in order, or None when the view
    changed inside what it holds. A reply matches the model's turn that recorded it."""
    if len(held) > len(view):
        return None
    for (name, h, _), m in zip(held, view, strict=False):
        reply = m.role == "assistant" and name == REPLY and h == hash(m.content)
        if (name, h) != (m.name, hash(m.content)) and not reply:
            return None
    return len(held)


def beyond(view: list[Message], held: Held) -> int:
    """The characters a session holds beyond the view: what it holds that the view no longer shows,
    less the stand-ins the view shows in their place."""
    shown = Counter((m.name, hash(m.content)) for m in view)
    replies = Counter(hash(m.content) for m in view if m.role == "assistant")  # two alike are two
    have = {(n, h) for n, h, _ in held}
    gone = 0
    for n, h, c in held:
        pool, key = (replies, h) if n == REPLY else (shown, (n, h))
        if pool[key] > 0:
            pool[key] -= 1
        else:
            gone += c
    return gone - sum(
        len(m.content) for m in view if m.folded and (m.name, hash(m.content)) not in have
    )


def named(held: Held) -> dict[str, int]:
    return {name: h for name, h, _ in held if name is not None and name != REPLY}


def prompt(messages: list[Message]) -> str:
    """A start's prompt: the conversation as a transcript when it has the model's turns, else plain."""
    return transcript(messages) if any(m.role == "assistant" for m in messages) else plain(messages)


def refuse_images(messages: list[Message], error: type[RuntimeError]) -> None:
    """Refuses a view that holds an image before anything is started: the program is handed text, and an
    image left out would be answered for as if it had been seen (ADR-0158 D7)."""
    if any(m.parts for m in messages):
        raise error(
            "the conversation holds an image, and this backend hands its program text alone"
        )


def plain(messages: list[Message]) -> str:
    """The messages' text alone, or their transcript when that text would begin with a slash: the program
    takes such a prompt, white space before it or not, for a command of its own."""
    text = "\n\n".join(m.content for m in messages)
    return transcript(messages) if re.match(r"[\s\ufeff]*/", text) else text


def transcript(messages: list[Message]) -> str:
    """The view as one prompt. Each entry keeps its role, so the model reads it as the conversation it is."""
    parts = []
    for m in messages:
        label = {"user": "USER", "assistant": "ASSISTANT", "system": "SYSTEM"}.get(
            m.role, m.role.upper()
        )
        parts.append(f"<{label}>\n{m.content}\n</{label}>")
    parts.append("<ASSISTANT>")
    return "\n\n".join(parts)
