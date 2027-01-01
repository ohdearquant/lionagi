"""A run's record kept by a store that needs no other program: the protocol a store implements, and
two stores that implement it, one in memory and one in a SQLite file (lionagi ADR-0147 D2).

The protocol covers a run's record only: the six methods the actor calls (`open`, `flush`,
`call_open`, `call_close`, `close` and `history`) and the five a flow and its readers call
(`open_flow`, `close_flow`, `steps`, `messages` and `result`). Every method is asynchronous, since a
host's store may be remote. A store keeps these rules, and a host's store keeps them too:

- every write names the run acting, which every method takes;
- every write has a key that is stable across retries: `(run, seq)` for an entry, the run id for
  opening and closing, `(run, turn, attempt)` for a model call. A retry with the same key and the same
  content is the same write; the same key with other content is refused as a conflict;
- one call writes a given record at most once, and a write that is refused writes nothing;
- a run may open with entries another run of the store holds (`Run.replays` and `Run.replayed`, ADR-0158
  D5). The reference is written with the run's first entries, in one write, and one to a run the store
  does not hold, or to more entries than its history has, is refused. `history` reads through it;
- a run closes in the word of its outcome, or, when an error or a cancellation ended it, as `failed`,
  `timed_out` or `cancelled` with that error's name and text (`Run.ending` and `Run.error`);
- entries are appended and never rewritten. The record is the durable account of a run; the bus's
  events are notifications and are not stored.

A store here holds four tables, as a run's rows have always been laid out: runs, messages (a run's
entries, keyed by the run's id as `session_id`), calls and the steps of a flow."""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar, get_args, runtime_checkable

from .checkpoint import entry_of, entry_row, row_json
from .record import Entry, Kind, ViewEntry, parts_of, parts_text

__all__ = (
    "CallStatus",
    "ErrorKind",
    "StoreError",
    "RunStore",
    "message_row",
    "InMemoryRunStore",
    "SqliteStore",
)

if TYPE_CHECKING:
    from .actor import Run

_T = TypeVar("_T")

# how a model call closed: a reply taken, a reply the backend refused to hand on, a call an interrupt
# cut, a call that raised or that the run's end left open
CallStatus = Literal["ok", "refused", "cut", "failed"]
_CALL_STATUSES = get_args(CallStatus)
_OUTCOMES = (
    "success",
    "continue",
    "exhausted",
    "refused",
    "stopped",
    "failed",
    "timed_out",
    "cancelled",
)
_ROLE = {Kind.INPUT: "user", Kind.SYSTEM: "system", Kind.TEXT: "assistant", Kind.RESULT: "tool"}


# why a store refused: no such run or call, the key held with other content, a malformed write, or
# what it keeps its rows in did not take it
ErrorKind = Literal["not_found", "conflict", "invalid", "unavailable"]
_ERROR_KINDS = get_args(ErrorKind)


class StoreError(Exception):
    """A store refused a write or a read. `kind` says why: `not_found` (no such run or call),
    `conflict` (the key is held with other content), `invalid` (the write itself is malformed) or
    `unavailable` (what holds the rows did not take it, such as a file that is locked or a full disk)."""

    kind: ErrorKind

    def __init__(self, message: str, kind: ErrorKind = "invalid"):
        if kind not in _ERROR_KINDS:
            raise ValueError(f"store error kind {kind!r} is not one of {', '.join(_ERROR_KINDS)}")
        super().__init__(message)
        self.kind = kind


@runtime_checkable
class RunStore(Protocol):
    """What the runtime asks of a store. A host adapts lionagi by implementing this, keeping the rules
    in the module's docstring; nothing else of the runtime touches storage."""

    async def open(
        self,
        run: Run,
        *,
        trigger: list[str] | None = None,
        continues: str | None = None,
        step: dict[str, Any] | None = None,
    ) -> None: ...

    async def flush(self, run: Run) -> int: ...

    async def call_open(self, run: Run, turn: int, model: str, view: list[ViewEntry]) -> str: ...

    async def call_close(
        self,
        run: Run,
        call: str,
        *,
        status: CallStatus,
        reply_seq: int | None = None,
        tokens_in: int | None = None,
        cost: float | None = None,
        error: str | None = None,
    ) -> None: ...

    async def close(self, run: Run) -> None: ...

    async def history(self, run_id: str) -> tuple[Entry, ...]: ...

    async def open_flow(
        self, flow_id: str, name: str, actor: str, *, trigger: list[str] | None = None
    ) -> None: ...

    async def close_flow(
        self, flow_id: str, outcome: str, output: Any, *, error: str | None = None
    ) -> None: ...

    async def steps(self, flow_run_id: str) -> list[dict]: ...

    async def messages(self, session_id: str) -> list[dict]: ...

    async def result(self, run_id: str) -> dict: ...


def message_row(e: Entry) -> dict:
    """An entry as a message row: its role, its text as the model read it, and the whole entry as
    `raw`, which `history` reads back. An input's images are in `raw` alone."""
    row = entry_row(e)
    d = row["meta"].get("directive")
    if isinstance(e.content, str):
        text = e.content
    elif "parts" in row:
        text = parts_text(parts_of(e.content))
    else:
        text = row_json(row["content"])
    return {
        "seq": e.seq,
        "role": _ROLE[e.kind],
        "kind": e.kind.value,
        "text": text,
        "raw": row_json(row),
        "turn": e.turn,
        "alias": e.alias,
        "directive": json.dumps(d) if d is not None else None,
    }


def _now() -> int:
    return time.time_ns() // 1_000_000


def _differs(held: dict, wanted: dict) -> list[str]:
    return [k for k, v in wanted.items() if held.get(k) != v]


class _Rows(Protocol):
    """One transaction's view of the four tables. Rows go in and come out as plain dicts."""

    def run(self, run_id: str) -> dict | None: ...
    def runs(
        self, actor: str | None, since: int | None, before: str | None, limit: int
    ) -> list[dict]: ...
    def put_run(self, row: dict) -> None: ...
    def set_run(self, run_id: str, cols: dict) -> None: ...
    def message(self, session_id: str, seq: int) -> dict | None: ...
    def put_message(self, row: dict) -> None: ...
    def messages(self, session_id: str, below: int | None = None) -> list[dict]: ...
    def last_seq(self, session_id: str) -> int | None: ...
    def call(self, call_id: str) -> dict | None: ...
    def last_call(self, session_id: str, turn: int) -> dict | None: ...
    def calls(self, session_id: str) -> list[dict]: ...
    def put_call(self, row: dict) -> None: ...
    def set_call(self, call_id: str, cols: dict) -> None: ...
    def step(self, flow_run_id: str, idx: int) -> dict | None: ...
    def steps(self, flow_run_id: str) -> list[dict]: ...
    def put_step(self, row: dict) -> None: ...
    def set_step_outcome(self, run_id: str, outcome: str) -> None: ...


def _open_run(t: _Rows, row: dict, step: dict | None, now: int) -> None:
    held = t.run(row["id"])
    if held is not None:
        if differs := _differs(held, row):
            raise StoreError(
                f"run {row['id']} is open already with another {', '.join(differs)}", "conflict"
            )
    if step is not None:
        had = t.step(step["flow_run_id"], step["idx"])
        if had is not None and (differs := _differs(had, step)):
            raise StoreError(
                f"step {step['idx']} of flow {step['flow_run_id']} is held with another {', '.join(differs)}",
                "conflict",
            )
    if held is None:
        t.put_run(
            {
                **row,
                "replays": None,
                "replayed": None,
                "outcome": None,
                "error": None,
                "cost": None,
                "turns": None,
                "output": None,
                "started": now,
                "ended": None,
            }
        )
    if step is not None and t.step(step["flow_run_id"], step["idx"]) is None:
        t.put_step({**step, "outcome": None})


def _close_run(t: _Rows, run_id: str, closing: dict, now: int) -> None:
    if closing["outcome"] not in _OUTCOMES:
        raise StoreError(
            f"outcome {closing['outcome']!r} is not one of {', '.join(_OUTCOMES)}", "invalid"
        )
    held = t.run(run_id)
    if held is None:
        raise StoreError(f"run {run_id} is not in this store", "not_found")
    if held["outcome"] is not None:
        if differs := _differs(held, closing):
            raise StoreError(
                f"run {run_id} is closed already with another {', '.join(differs)}", "conflict"
            )
        return
    t.set_run(run_id, {**closing, "ended": now})
    t.set_step_outcome(run_id, closing["outcome"])


def _held_run(t: _Rows, run_id: str) -> dict:
    held = t.run(run_id)
    if held is None:
        raise StoreError(f"run {run_id} is not in this store", "not_found")
    return held


def _holds(t: _Rows, run_id: str) -> int:
    """How many entries a run's history has: up to the last it wrote or, with none of its own, what it
    opened with, all of the run it continues or what it replays."""
    named = set()
    while (last := t.last_seq(run_id)) is None:
        held = _held_run(t, run_id)
        if held["continues"] is None or run_id in named:  # met twice: `history` refuses that chain
            return held["replayed"] or 0
        named.add(run_id)
        run_id = held["continues"]
    return last + 1


def _entry_at(t: _Rows, run_id: str, seq: int) -> dict | None:
    """The row a run's history has at `seq`: its own, or the one of the run it opened with. Most often
    the first read answers, as a conversation goes on from the end of the run before."""
    named = set()
    while (row := t.message(run_id, seq)) is None and run_id not in named:
        named.add(run_id)
        held = _held_run(t, run_id)
        run_id = held["continues"] or held["replays"] or run_id
    return row


def _said(row: dict) -> tuple[str, Any]:
    raw = json.loads(row["raw"])
    return raw["kind"], raw["content"]


def _link(t: _Rows, held: dict, run: Run, first: int) -> bool:
    """Whether the reference is still to be written on the run's row, refused when it cannot stand
    (ADR-0158 D5). `first`: the seq of the first entry the run writes itself. Of the entries replayed
    the last is compared with the one the store has there: what it says, not the turn it came in or the
    messages it was compiled from, which are the conversation's own."""
    run_id, replays, replayed = run.id, run.replays, run.replayed
    if held["replays"] is not None:
        if differs := _differs(held, {"replays": replays, "replayed": replayed}):
            raise StoreError(
                f"run {run_id} replays another run already, with another {', '.join(differs)}",
                "conflict",
            )
        return False
    if first != replayed:
        raise StoreError(
            f"run {run_id} replays {replayed} entries of run {replays} and its own begin at {first}",
            "invalid",
        )
    if replayed > (has := _holds(t, replays)):
        raise StoreError(
            f"run {run_id} replays {replayed} entries of run {replays}, which has {has}", "invalid"
        )
    there, own = _entry_at(t, replays, replayed - 1), message_row(run.record.entries[replayed - 1])
    if there is None or _said(there) != _said(own):
        raise StoreError(
            f"run {run_id} replays {replayed} entries of run {replays}, whose entry at seq "
            f"{replayed - 1} is another",
            "invalid",
        )
    return True


class _TableStore:
    """The protocol over four tables; a subclass gives `_tx`, which runs a function on one
    transaction's `_Rows` and returns what it returns, all of its writes or none."""

    async def _tx(self, fn: Callable[[_Rows], _T], *, write: bool) -> _T:
        raise NotImplementedError

    async def open(
        self,
        run: Run,
        *,
        trigger: list[str] | None = None,
        continues: str | None = None,
        step: dict[str, Any] | None = None,
    ) -> None:
        """The run's row, naming what started it. A run that continues another writes none of the history
        it replays: those entries are rows of the run it continues. A run that is a step of a flow
        writes its step row with its own, in one write."""
        row = {
            "id": run.id,
            "session_id": run.id,
            "actor": run.actor.name,
            "profile": run.profile.name,
            "bounds": json.dumps(run.bounds),
            "trigger": json.dumps(trigger) if trigger is not None else None,
            "continues": continues,
        }
        step_row = None
        if step is not None:
            step_row = {
                "flow_run_id": step["flow_run_id"],
                "idx": step["idx"],
                "name": step["name"],
                "profile": run.profile.name,
                "run_id": run.id,
                "inputs_from": json.dumps(step["inputs_from"])
                if step.get("inputs_from") is not None
                else None,
            }
        now = _now()
        await self._tx(lambda t: _open_run(t, row, step_row, now), write=True)

    async def flush(self, run: Run) -> int:
        """Every entry appended since the last flush, as message rows, in one write; how many rows were
        new. A row the store holds already is the same write again when it is the same row, and refuses
        the whole flush when it is not. The first flush of a run that replays another's entries writes
        the reference with them."""
        first, end = run.store_flushed, len(run.record)
        rows = [message_row(e) for e in run.record.entries[first:end]]
        now = _now()

        def write(t: _Rows) -> int:
            held_run = _held_run(t, run.id)
            link = run.replays is not None and _link(t, held_run, run, first)
            new = []
            for r in rows:
                held = t.message(run.id, r["seq"])
                if held is None:
                    new.append(r)
                elif differs := _differs(held, r):
                    raise StoreError(
                        f"run {run.id} holds another entry at seq {r['seq']} (its {', '.join(differs)})",
                        "conflict",
                    )
            if link:
                t.set_run(run.id, {"replays": run.replays, "replayed": run.replayed})
            for r in new:
                t.put_message({"session_id": run.id, **r, "created": now})
            return len(new)

        written = await self._tx(write, write=True)
        run.store_flushed = end
        return written

    async def call_open(self, run: Run, turn: int, model: str, view: list[ViewEntry]) -> str:
        """A call row naming the entries rendered into the request; its id, `run:turn:attempt`, which
        `call_close` closes. Opening again a call that is still open with the same fields is the same
        write and returns its id."""
        # a hidden entry and one standing as a summary are both rendered as a placeholder, not their value
        shown = [v.entry.seq for v in view if not v.hidden and v.summary is None]
        folded = [v.entry.seq for v in view if v.hidden or v.summary is not None]
        fields = {
            "session_id": run.id,
            "turn": turn,
            "model": model,
            "seq_from": min(shown, default=0),
            "seq_to": max(shown, default=0),
            "folded": json.dumps(folded),
        }
        now = _now()

        def write(t: _Rows) -> str:
            _held_run(t, run.id)
            last = t.last_call(run.id, turn)
            if last is not None and last["status"] == "open" and not _differs(last, fields):
                return last["id"]
            attempt = (last["attempt"] if last is not None else 0) + 1
            call_id = f"{run.id}:{turn}:{attempt}"
            t.put_call(
                {
                    "id": call_id,
                    **fields,
                    "attempt": attempt,
                    "status": "open",
                    "reply_seq": None,
                    "tokens_in": None,
                    "cost": None,
                    "duration_ms": None,
                    "error": None,
                    "opened": now,
                    "closed": None,
                }
            )
            return call_id

        call_id = await self._tx(write, write=True)
        run.store_call_started = time.monotonic()
        return call_id

    async def call_close(
        self,
        run: Run,
        call: str,
        *,
        status: CallStatus,
        reply_seq: int | None = None,
        tokens_in: int | None = None,
        cost: float | None = None,
        error: str | None = None,
    ) -> None:
        if status not in _CALL_STATUSES:
            raise ValueError(f"call status {status!r} is not one of {', '.join(_CALL_STATUSES)}")
        if status == "ok" and reply_seq is None:
            raise StoreError(f"call {call}: an ok call names the seq of its reply", "invalid")
        closing = {
            "status": status,
            "reply_seq": reply_seq,
            "tokens_in": tokens_in,
            "cost": cost,
            "error": error,
        }
        ms = int((time.monotonic() - run.store_call_started) * 1000)
        now = _now()

        def write(t: _Rows) -> None:
            held = t.call(call)
            if held is None or held["session_id"] != run.id:
                raise StoreError(f"run {run.id} has no call {call}", "not_found")
            if held["status"] != "open":
                if differs := _differs(held, closing):
                    raise StoreError(
                        f"call {call} is closed already with another {', '.join(differs)}",
                        "conflict",
                    )
                return
            t.set_call(call, {**closing, "duration_ms": ms, "closed": now})

        await self._tx(write, write=True)

    async def close(self, run: Run) -> None:
        """What is left to write, then the outcome. Closing again with the same outcome is the same write."""
        await self.flush(run)
        ended = type(run.outcome).__name__.lower() if run.outcome is not None else run.ending
        # what is known of the cost, and never a zero for calls nobody priced; a cost the run read as
        # spent (NaN) has no figure
        priced = math.isfinite(run.cost) and (run.cost > 0 or not run.unpriced)
        closing = {
            "outcome": ended or "stopped",
            "error": run.error,
            "cost": run.cost if priced else None,
            "turns": run.turn,
            "output": row_json(run.output) if run.output is not None else None,
        }
        now = _now()
        await self._tx(lambda t: _close_run(t, run.id, closing, now), write=True)

    async def history(self, run_id: str) -> tuple[Entry, ...]:
        """Every entry of `run_id`'s record, in seq order, which is what a run that continues it replays:
        its own after those it opened with, read from the run it continues, whole, or from the run it
        replays, as many as it replays, and so on back. A run of the chain the store does not hold is
        `not_found`; a chain that comes back to a run is `invalid`."""

        def read(t: _Rows) -> list[list[dict]]:
            runs: list[list[dict]] = []
            named: dict[str, None] = {}  # in the order met
            at: str | None = run_id
            below: int | None = (
                None  # the least any run on the way replays: past it, not this record's
            )
            while at is not None:
                if at in named:
                    raise StoreError(
                        f"run {at} continues itself through {' <- '.join(named)}", "invalid"
                    )
                named[at] = None
                held = _held_run(t, at)
                runs.append(t.messages(at, below))
                at = held["continues"]
                if held["replays"] is not None:
                    at, replayed = held["replays"], held["replayed"]
                    below = replayed if below is None else min(below, replayed)
            return runs

        entries = []
        for rows in reversed(await self._tx(read, write=False)):
            for r in rows:
                e = entry_of(json.loads(r["raw"]))
                if e is not None:
                    entries.append(e)
        return tuple(entries)

    async def open_flow(
        self, flow_id: str, name: str, actor: str, *, trigger: list[str] | None = None
    ) -> None:
        """A flow's own run row, under the profile `flow:<name>`. It holds no entry: the flow makes no
        call of its own, and its steps' runs name it."""
        row = {
            "id": flow_id,
            "session_id": flow_id,
            "actor": actor,
            "profile": f"flow:{name}",
            "bounds": None,
            "trigger": json.dumps(trigger) if trigger is not None else None,
            "continues": None,
        }
        now = _now()
        await self._tx(lambda t: _open_run(t, row, None, now), write=True)

    async def close_flow(
        self, flow_id: str, outcome: str, output: Any, *, error: str | None = None
    ) -> None:
        """The flow's outcome and output, no cost and no turn of its own: those are its steps' rows."""
        closing = {
            "outcome": outcome,
            "error": error,
            "cost": None,
            "turns": 0,
            "output": row_json(output) if output is not None else None,
        }
        now = _now()
        await self._tx(lambda t: _close_run(t, flow_id, closing, now), write=True)

    async def steps(self, flow_run_id: str) -> list[dict]:
        """A flow run's step rows, in order."""
        return await self._tx(lambda t: t.steps(flow_run_id), write=False)

    async def messages(self, session_id: str) -> list[dict]:
        """The message rows a run wrote itself, in seq order; those it opened with are under the run its
        row names, and `history` reads them all."""
        return await self._tx(lambda t: t.messages(session_id), write=False)

    async def result(self, run_id: str) -> dict:
        """A run's row with its outcome and output; a run the store does not hold is `not_found`."""
        return await self._tx(lambda t: _held_run(t, run_id), write=False)

    async def calls(self, run_id: str) -> list[dict]:
        """A run's call rows, by turn and attempt. Not part of the protocol: a reading aid."""
        return await self._tx(lambda t: t.calls(run_id), write=False)

    async def runs(
        self,
        *,
        actor: str | None = None,
        since: datetime | None = None,
        before: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """The rows of the runs and flows here, the one that reached the store last first, at most `limit`. `actor`
        keeps those of one actor and `since` those that started then or later. `before` is the id of a run, and gives
        those the store had before it: with the last id of a page, the next page, whatever was opened meanwhile. Not
        part of the protocol: a reading aid."""
        if limit < 1:
            raise ValueError(f"a page of runs holds one or more, not {limit}")
        at = None if since is None else math.floor(since.timestamp() * 1000)

        def read(t: _Rows) -> list[dict]:
            if before is not None:
                _held_run(t, before)
            return t.runs(actor, at, before, limit)

        return await self._tx(read, write=False)


class _MemoryRows:
    def __init__(self, store: InMemoryRunStore):
        self.s = store

    def run(self, run_id: str) -> dict | None:
        held = self.s._runs.get(run_id)
        return dict(held) if held is not None else None

    def runs(
        self, actor: str | None, since: int | None, before: str | None, limit: int
    ) -> list[dict]:
        held = self.s._arrived
        end = len(held) if before is None else self.s._places[before]
        rows = (held[i] for i in range(end - 1, -1, -1))
        kept = (
            r
            for r in rows
            if (actor is None or r["actor"] == actor) and (since is None or r["started"] >= since)
        )
        return [dict(r) for r in islice(kept, limit)]

    def put_run(self, row: dict) -> None:
        held = self.s._runs[row["id"]] = dict(row)
        self.s._places[row["id"]] = len(self.s._arrived)
        self.s._arrived.append(held)

    def set_run(self, run_id: str, cols: dict) -> None:
        self.s._runs[run_id].update(cols)

    def message(self, session_id: str, seq: int) -> dict | None:
        held = self.s._messages.get(session_id, {}).get(seq)
        return dict(held) if held is not None else None

    def put_message(self, row: dict) -> None:
        self.s._messages.setdefault(row["session_id"], {})[row["seq"]] = dict(row)

    def messages(self, session_id: str, below: int | None = None) -> list[dict]:
        box = self.s._messages.get(session_id, {})
        return [dict(box[k]) for k in sorted(box) if below is None or k < below]

    def last_seq(self, session_id: str) -> int | None:
        return max(self.s._messages.get(session_id, ()), default=None)

    def call(self, call_id: str) -> dict | None:
        held = self.s._calls.get(call_id)
        return dict(held) if held is not None else None

    def last_call(self, session_id: str, turn: int) -> dict | None:
        call_id = self.s._last_calls.get((session_id, turn))
        return self.call(call_id) if call_id is not None else None

    def calls(self, session_id: str) -> list[dict]:
        mine = self.s._calls_of.get(session_id, ())
        return [dict(c) for c in sorted(mine, key=lambda c: (c["turn"], c["attempt"]))]

    def put_call(self, row: dict) -> None:
        held = self.s._calls[row["id"]] = dict(row)
        self.s._calls_of.setdefault(row["session_id"], []).append(held)
        self.s._last_calls[row["session_id"], row["turn"]] = row["id"]

    def set_call(self, call_id: str, cols: dict) -> None:
        self.s._calls[call_id].update(cols)

    def step(self, flow_run_id: str, idx: int) -> dict | None:
        held = self.s._steps.get(flow_run_id, {}).get(idx)
        return dict(held) if held is not None else None

    def steps(self, flow_run_id: str) -> list[dict]:
        box = self.s._steps.get(flow_run_id, {})
        return [dict(box[k]) for k in sorted(box)]

    def put_step(self, row: dict) -> None:
        held = self.s._steps.setdefault(row["flow_run_id"], {})[row["idx"]] = dict(row)
        self.s._steps_of.setdefault(row["run_id"], []).append(held)

    def set_step_outcome(self, run_id: str, outcome: str) -> None:
        for st in self.s._steps_of.get(run_id, ()):
            st["outcome"] = outcome


class InMemoryRunStore(_TableStore):
    """The default store: a run's record in this process's memory, gone when the process ends. Every
    write checks before it changes anything, so a refused write leaves the tables as they were."""

    def __init__(self) -> None:
        self._runs: dict[str, dict] = {}
        self._messages: dict[str, dict[int, dict]] = {}
        self._calls: dict[str, dict] = {}
        self._last_calls: dict[
            tuple[str, int], str
        ] = {}  # a turn's newest call: attempts only go up
        self._steps: dict[str, dict[int, dict]] = {}
        # the runs as they arrived, and where each stands, so a page of them starts at its place
        self._arrived: list[dict] = []
        self._places: dict[str, int] = {}
        # the same rows found by their run, so a run's open and close read no other run's
        self._calls_of: dict[str, list[dict]] = {}
        self._steps_of: dict[str, list[dict]] = {}

    async def _tx(self, fn: Callable[[_Rows], _T], *, write: bool) -> _T:
        return fn(_MemoryRows(self))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, actor TEXT, profile TEXT NOT NULL, bounds TEXT,
    trigger TEXT, continues TEXT, replays TEXT, replayed INTEGER, outcome TEXT, error TEXT, cost REAL,
    turns INTEGER, output TEXT, started INTEGER NOT NULL, ended INTEGER
);
CREATE TABLE IF NOT EXISTS messages (
    session_id TEXT NOT NULL, seq INTEGER NOT NULL, role TEXT NOT NULL, kind TEXT NOT NULL,
    text TEXT NOT NULL, raw TEXT NOT NULL, turn INTEGER, alias TEXT, directive TEXT,
    created INTEGER NOT NULL, PRIMARY KEY (session_id, seq)
);
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, turn INTEGER NOT NULL, attempt INTEGER NOT NULL,
    model TEXT, seq_from INTEGER, seq_to INTEGER, folded TEXT, status TEXT NOT NULL,
    reply_seq INTEGER, tokens_in INTEGER, cost REAL, duration_ms INTEGER, error TEXT,
    opened INTEGER NOT NULL, closed INTEGER, UNIQUE (session_id, turn, attempt)
);
CREATE TABLE IF NOT EXISTS steps (
    flow_run_id TEXT NOT NULL, idx INTEGER NOT NULL, name TEXT, profile TEXT, run_id TEXT NOT NULL,
    inputs_from TEXT, outcome TEXT, PRIMARY KEY (flow_run_id, idx)
);
CREATE INDEX IF NOT EXISTS steps_by_run ON steps (run_id);
"""


_MOST = 2**63 - 1  # SQLite's largest integer: no seq reaches it


class _SqliteRows:
    def __init__(self, conn: sqlite3.Connection):
        self.c = conn

    def _one(self, sql: str, *args: Any) -> dict | None:
        row = self.c.execute(sql, args).fetchone()
        return dict(row) if row is not None else None

    def _all(self, sql: str, *args: Any) -> list[dict]:
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def _insert(self, table: str, row: dict) -> None:
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        # table and column names are literals of this module's row builders; values are bound
        sql = f"INSERT INTO {table} ({cols}) VALUES ({marks})"  # noqa: S608
        self.c.execute(sql, tuple(row.values()))

    def _update(self, table: str, where: str, key: tuple, cols: dict) -> None:
        sets = ", ".join(f"{k} = ?" for k in cols)
        sql = f"UPDATE {table} SET {sets} WHERE {where}"  # noqa: S608 -- literals, as in _insert
        self.c.execute(sql, (*cols.values(), *key))

    def run(self, run_id: str) -> dict | None:
        return self._one("SELECT * FROM runs WHERE id = ?", run_id)

    def runs(
        self, actor: str | None, since: int | None, before: str | None, limit: int
    ) -> list[dict]:
        asked = {
            "actor = ?": actor,
            "started >= ?": since,
            "rowid < (SELECT rowid FROM runs WHERE id = ?)": before,
        }
        given = {part: value for part, value in asked.items() if value is not None}
        where = f"WHERE {' AND '.join(given)} " if given else ""
        sql = f"SELECT * FROM runs {where}ORDER BY rowid DESC LIMIT ?"  # noqa: S608 -- literals
        return self._all(sql, *given.values(), limit)

    def put_run(self, row: dict) -> None:
        self._insert("runs", row)

    def set_run(self, run_id: str, cols: dict) -> None:
        self._update("runs", "id = ?", (run_id,), cols)

    def message(self, session_id: str, seq: int) -> dict | None:
        return self._one("SELECT * FROM messages WHERE session_id = ? AND seq = ?", session_id, seq)

    def put_message(self, row: dict) -> None:
        self._insert("messages", row)

    def messages(self, session_id: str, below: int | None = None) -> list[dict]:
        return self._all(
            "SELECT * FROM messages WHERE session_id = ? AND seq < ? ORDER BY seq",
            session_id,
            _MOST if below is None else below,
        )

    def last_seq(self, session_id: str) -> int | None:
        return self._one("SELECT MAX(seq) AS seq FROM messages WHERE session_id = ?", session_id)[
            "seq"
        ]

    def call(self, call_id: str) -> dict | None:
        return self._one("SELECT * FROM calls WHERE id = ?", call_id)

    def last_call(self, session_id: str, turn: int) -> dict | None:
        return self._one(
            "SELECT * FROM calls WHERE session_id = ? AND turn = ? ORDER BY attempt DESC LIMIT 1",
            session_id,
            turn,
        )

    def calls(self, session_id: str) -> list[dict]:
        return self._all(
            "SELECT * FROM calls WHERE session_id = ? ORDER BY turn, attempt", session_id
        )

    def put_call(self, row: dict) -> None:
        self._insert("calls", row)

    def set_call(self, call_id: str, cols: dict) -> None:
        self._update("calls", "id = ?", (call_id,), cols)

    def step(self, flow_run_id: str, idx: int) -> dict | None:
        return self._one("SELECT * FROM steps WHERE flow_run_id = ? AND idx = ?", flow_run_id, idx)

    def steps(self, flow_run_id: str) -> list[dict]:
        return self._all("SELECT * FROM steps WHERE flow_run_id = ? ORDER BY idx", flow_run_id)

    def put_step(self, row: dict) -> None:
        self._insert("steps", row)

    def set_step_outcome(self, run_id: str, outcome: str) -> None:
        self.c.execute("UPDATE steps SET outcome = ? WHERE run_id = ?", (outcome, run_id))


class SqliteStore(_TableStore):
    """A run's record in a SQLite file, through the standard library's `sqlite3`, so it outlives the
    process and a later run can continue from it. Each method is one transaction, run on a worker
    thread so the event loop does not wait on the disk. Close it with `disconnect()`, or use it as a
    context manager."""

    def __init__(self, path: str | Path):
        self.path = path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = sqlite3.connect(
            str(path), check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if str(path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)

    def __enter__(self) -> SqliteStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.disconnect()

    def disconnect(self) -> None:
        """Close the file. A store that is disconnected refuses every call; disconnecting again is a no-op."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _run(self, fn: Callable[[_Rows], _T], write: bool) -> _T:
        with self._lock:
            conn = self._conn
            if conn is None:
                raise StoreError(f"the store at {self.path} is disconnected", "invalid")
            try:
                conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                out = fn(_SqliteRows(conn))
                conn.execute("COMMIT")
            except BaseException as e:
                failed = e if isinstance(e, sqlite3.Error) else None
                try:
                    if conn.in_transaction:  # SQLite may have ended it itself, on a full disk say
                        conn.execute("ROLLBACK")
                except sqlite3.Error as unended:
                    failed = failed or unended
                if failed is not None:
                    raise StoreError(f"the store at {self.path}: {failed}", "unavailable") from e
                raise
            return out

    async def _tx(self, fn: Callable[[_Rows], _T], *, write: bool) -> _T:
        return await asyncio.to_thread(self._run, fn, write)
