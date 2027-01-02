"""A conversation with an actor: one run that stays open, the other side's messages arriving as
INPUT on its record, every entry handed to `say` as the record grows.

The record is the memory. Every message and every turn is in it, the model reads it whole through
its view, and the view folds itself once past the request's budget; nothing is summarized into a
cursor between messages. A turn without a command is the reply: the loop waits for the next message
instead of nagging about idleness (`RunRequest.wait`). A turn with commands runs them and the model
reads the results before it replies; the other side sees each turn as it lands.

`entry_row` and `load_log` are the log's two directions: one JSON object per entry, and a log read
back as a run's history (`RunRequest.history`), so a conversation continues from its own record.
They live in `lionagi.runtime.checkpoint`, beside `entry_of`, so a served run's log is the same.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from lionagi.runtime.actor import Actor, Profile, Run, RunRequest
from lionagi.runtime.bus import Event
from lionagi.runtime.record import Entry, Kind, parts_of

__all__ = ("END", "chat", "line")

END = ("/quit", "/exit", "/q")  # what the person types to end the conversation


def _no_out(run: Run, output: Any) -> str:
    """The conversation's gate: a turn with OUT{} is refused, the person ends the conversation."""
    return "this conversation has no OUT{}: the person ends it, not you; reply in text"


async def chat(
    actor: Actor,
    profile: Profile,
    backend: Any,
    ask: Callable[[], Awaitable[str | None]],
    *,
    say: Callable[[Entry], None] = lambda e: print(line(e)),
    first: str | None = None,
    max_turns: int | None = None,
    origin: str = "console",
    history: tuple[Entry, ...] = (),
    replays: str | None = None,
    notice: str | None = None,
) -> Run | None:
    """Run one conversation. `ask` returns the next message, or None to end; `say` gets each record
    entry once, in order, as the run grows, the replayed `history` included, and whatever the record
    holds when the run ends however it ends. `replays` names the run of the same store that `history` is
    the whole of, and its entries are then not written again. The first message is asked for when `first` is None. A
    `notice` reaches the model as an inbound INPUT from `origin` in the first turn: what the console
    knows and the model must hear (a previous session that ended with commands unsettled). `max_turns`
    left out is the profile's, and 200 where it names none.

    A conversation ended before its first message starts no run and returns None; what that means
    for the process (a console exits, a server keeps serving) is the caller's to decide."""
    said = 0  # how many entries of the record
    mine: Run | None = None  # the actor may have other runs, and their events are on its bus too

    def flush(run: Run) -> None:
        nonlocal said
        while said < len(run.record):
            say(run.record.by_seq(said))
            said += 1

    def heard(run: Run, text: str, turn: int) -> None:
        # on the record itself: the actor's inbox is taken by whichever run has the next turn
        handle = uuid.uuid4().hex[:8]
        run.record.append(Kind.INPUT, text, turn=turn, inbound=handle, origin=origin, reply=False)

    async def wait(run: Run) -> bool:
        flush(run)
        text = await ask()
        if text is None or text.strip() in END:
            return False
        heard(run, text, run.turn)
        return True

    def landed(event: Event) -> None:
        """Each command's request and result say what has landed by then, so a slow tool holds back neither
        the turn's message nor its settled siblings."""
        nonlocal mine
        if event.kind == "run.started" and actor.runs[event.payload["run"]].request is request:
            mine = actor.runs[event.payload["run"]]
            if notice:
                heard(mine, notice, 1)
        if mine is not None and event.payload.get("run") == mine.id:
            flush(mine)

    opening = first if first is not None else await ask()
    if opening is None or opening.strip() in END:
        return None
    request = RunRequest(
        inputs=(opening,),
        max_turns=profile.defaults.get("max_turns", 200) if max_turns is None else max_turns,
        wait=wait,
        history=history,
        replays=replays if history else None,
        replayed=len(history) if replays is not None else None,
        # a plain profile's model is told of no OUT{}, so there is none to refuse
        accept=None if profile.language == "plain" else _no_out,
    )
    off = actor.bus.subscribe("*", landed)
    try:
        return await actor.run(profile, request, backend)
    finally:
        off()
        if mine is not None:  # the record is the log's, whole, however the run ended
            flush(mine)


def line(e: Entry) -> str:
    """The record's own line for an entry: `[seq name turn] content`, a notice cut at 600 characters,
    which says so, and an image as `[image]`."""
    parts = parts_of(e.content)
    if parts is None:
        text = str(e.content)
    else:
        text = " ".join(p if isinstance(p, str) else "[image]" for p in parts)
    if e.kind is Kind.SYSTEM and len(text) > 600:
        text = f"{text[:600]}… ({len(text) - 600} more characters)"
    head = f"[{e.seq:>3} {e.name:>6} t{e.turn}]"
    if e.kind is Kind.INPUT and e.meta.get("inbound"):
        head += f" {e.meta['origin']}:"
    return head + " " + text.replace("\n", "\n" + " " * 18)
