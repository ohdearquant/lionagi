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
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar, get_args, runtime_checkable

from .checkpoint import entry_of, entry_row, row_json
from .record import Entry, Kind, ViewEntry

__all__ = (
    "CallStatus",
    "ErrorKind",
    "StoreError",
    "RunStore",
    "message_row",
    "MemoryStore",
    "SqliteStore",
)

if TYPE_CHECKING:
    from .actor import Run

_T = TypeVar("_T")

# how a model call closed: a reply taken, a reply the backend refused to hand on, a call an interrupt
# cut, a call that raised or that the run's end left open
CallStatus = Literal["ok", "refused", "cut", "failed"]
_CALL_STATUSES = get_args(CallStatus)
_OUTCOMES = ("success", "continue", "exhausted", "refused", "stopped")
_ROLE = {Kind.INPUT: "user", Kind.SYSTEM: "system", Kind.TEXT: "assistant", Kind.RESULT: "tool"}


# why a store refused: no such run or call, the key held with other content, a malformed write
ErrorKind = Literal["not_found", "conflict", "invalid"]
_ERROR_KINDS = get_args(ErrorKind)


class StoreError(Exception):
    """A store refused a write or a read. `kind` says why: `not_found` (no such run or call),
    `conflict` (the key is held with other content) or `invalid` (the write itself is malformed)."""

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

    async def close_flow(self, flow_id: str, outcome: str, output: Any) -> None: ...

    async def steps(self, flow_run_id: str) -> list[dict]: ...

    async def messages(self, session_id: str) -> list[dict]: ...

    async def result(self, run_id: str) -> dict: ...


def message_row(e: Entry) -> dict:
    """An entry as a message row: its role, its text as the model read it, and the whole entry as
    `raw`, which `history` reads back."""
    row = entry_row(e)
    d = row["meta"].get("directive")
    return {
        "seq": e.seq,
        "role": _ROLE[e.kind],
        "kind": e.kind.value,
        "text": e.content if isinstance(e.content, str) else row_json(row["content"]),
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
    def put_run(self, row: dict) -> None: ...
    def set_run(self, run_id: str, cols: dict) -> None: ...
    def message(self, session_id: str, seq: int) -> dict | None: ...
    def put_message(self, row: dict) -> None: ...
    def messages(self, session_id: str) -> list[dict]: ...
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
                "outcome": None,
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
        run.store_flushed = len(run.request.history) if continues is not None else 0

    async def flush(self, run: Run) -> int:
        """Every entry appended since the last flush, as message rows, in one write; how many rows were
        new. A row the store holds already is the same write again when it is the same row, and refuses
        the whole flush when it is not."""
        end = len(run.record)
        rows = [message_row(e) for e in run.record.entries[run.store_flushed : end]]
        now = _now()

        def write(t: _Rows) -> int:
            _held_run(t, run.id)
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
        closing = {
            "outcome": type(run.outcome).__name__.lower() if run.outcome is not None else "stopped",
            # a cost the run read as spent (NaN) has no figure
            "cost": run.cost if math.isfinite(run.cost) else None,
            "turns": run.turn,
            "output": row_json(run.output) if run.output is not None else None,
        }
        now = _now()
        await self._tx(lambda t: _close_run(t, run.id, closing, now), write=True)

    async def history(self, run_id: str) -> tuple[Entry, ...]:
        """The entries a run that continues `run_id` replays, in seq order: the entries of that run after
        those of every run its `continues` chain names, oldest first. A run of the chain the store does
        not hold is `not_found`; a chain that comes back to a run is `invalid`."""

        def read(t: _Rows) -> list[list[dict]]:
            runs: list[list[dict]] = []
            named: list[str] = []
            at: str | None = run_id
            while at is not None:
                if at in named:
                    raise StoreError(
                        f"run {at} continues itself through {' <- '.join(named)}", "invalid"
                    )
                named.append(at)
                held = _held_run(t, at)
                runs.append(t.messages(at))
                at = held["continues"]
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

    async def close_flow(self, flow_id: str, outcome: str, output: Any) -> None:
        """The flow's outcome and output, no cost and no turn of its own: those are its steps' rows."""
        closing = {
            "outcome": outcome,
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
        """A run's message rows, in seq order."""
        return await self._tx(lambda t: t.messages(session_id), write=False)

    async def result(self, run_id: str) -> dict:
        """A run's row with its outcome and output; a run the store does not hold is `not_found`."""
        return await self._tx(lambda t: _held_run(t, run_id), write=False)

    async def calls(self, run_id: str) -> list[dict]:
        """A run's call rows, by turn and attempt. Not part of the protocol: a reading aid."""
        return await self._tx(lambda t: t.calls(run_id), write=False)


class _MemoryRows:
    def __init__(self, store: MemoryStore):
        self.s = store

    def run(self, run_id: str) -> dict | None:
        held = self.s._runs.get(run_id)
        return dict(held) if held is not None else None

    def put_run(self, row: dict) -> None:
        self.s._runs[row["id"]] = dict(row)

    def set_run(self, run_id: str, cols: dict) -> None:
        self.s._runs[run_id].update(cols)

    def message(self, session_id: str, seq: int) -> dict | None:
        held = self.s._messages.get(session_id, {}).get(seq)
        return dict(held) if held is not None else None

    def put_message(self, row: dict) -> None:
        self.s._messages.setdefault(row["session_id"], {})[row["seq"]] = dict(row)

    def messages(self, session_id: str) -> list[dict]:
        box = self.s._messages.get(session_id, {})
        return [dict(box[k]) for k in sorted(box)]

    def call(self, call_id: str) -> dict | None:
        held = self.s._calls.get(call_id)
        return dict(held) if held is not None else None

    def last_call(self, session_id: str, turn: int) -> dict | None:
        call_id = self.s._last_calls.get((session_id, turn))
        return self.call(call_id) if call_id is not None else None

    def calls(self, session_id: str) -> list[dict]:
        mine = [c for c in self.s._calls.values() if c["session_id"] == session_id]
        return [dict(c) for c in sorted(mine, key=lambda c: (c["turn"], c["attempt"]))]

    def put_call(self, row: dict) -> None:
        self.s._calls[row["id"]] = dict(row)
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
        self.s._steps.setdefault(row["flow_run_id"], {})[row["idx"]] = dict(row)

    def set_step_outcome(self, run_id: str, outcome: str) -> None:
        for box in self.s._steps.values():
            for st in box.values():
                if st["run_id"] == run_id:
                    st["outcome"] = outcome


class MemoryStore(_TableStore):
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

    async def _tx(self, fn: Callable[[_Rows], _T], *, write: bool) -> _T:
        return fn(_MemoryRows(self))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, actor TEXT, profile TEXT NOT NULL, bounds TEXT,
    trigger TEXT, continues TEXT, outcome TEXT, cost REAL, turns INTEGER, output TEXT,
    started INTEGER NOT NULL, ended INTEGER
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
"""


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

    def put_run(self, row: dict) -> None:
        self._insert("runs", row)

    def set_run(self, run_id: str, cols: dict) -> None:
        self._update("runs", "id = ?", (run_id,), cols)

    def message(self, session_id: str, seq: int) -> dict | None:
        return self._one("SELECT * FROM messages WHERE session_id = ? AND seq = ?", session_id, seq)

    def put_message(self, row: dict) -> None:
        self._insert("messages", row)

    def messages(self, session_id: str) -> list[dict]:
        return self._all("SELECT * FROM messages WHERE session_id = ? ORDER BY seq", session_id)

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
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                out = fn(_SqliteRows(conn))
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
            return out

    async def _tx(self, fn: Callable[[_Rows], _T], *, write: bool) -> _T:
        return await asyncio.to_thread(self._run, fn, write)
