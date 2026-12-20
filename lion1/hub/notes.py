"""Notes for the hub's agents: per profile, persistent, named, offered to the model as commands.

The runtime keeps no notes (lionagi ADR-0147 D3): a run's record is its own, and what outlives a run
is the host's to keep. The hub is such a host. It keeps each profile's notes in khive (ADR-0025 D6)
and offers them as commands: `note.put`, `note.get`, `note.list`, `note.find`, `note.delete`, and
`note.read` for another profile's notes under the `note.read` privilege. `install` registers them on
an actor together with a notification section that names, on a run's first turn, the notes its
profile already keeps, so none goes unread.

A note's value carries provenance: which run wrote it, at which sequence of its record.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from pydantic import BaseModel

from hub.khive import Khive, KhiveError, lit
from lion1 import Actor, Context, Handler, Profile, Run
from lion1.actor import _text  # a value as the model reads it, the size note.list tells

__all__ = (
    "Note",
    "NoteStore",
    "KhiveNoteStore",
    "NotePut",
    "NoteList",
    "NoteFind",
    "NoteGet",
    "NoteDelete",
    "NoteRead",
    "SPECS",
    "COMMANDS",
    "install",
    "installed",
)

TOLD = 10  # the first notification names this many of the notes already kept, then counts the rest
_TOKEN = re.compile(r"[\w.:/-]+")  # a store's key or run id written as itself; anything else is quoted


@dataclass(frozen=True)
class Note:
    key: str
    value: Any
    run: str  # the run that wrote it
    seq: int  # the record sequence of the write
    version: int = 1

    def to_dict(self) -> dict:
        return asdict(self)


class NoteStore(Protocol):
    def get(self, key: str) -> Note | None: ...
    def put(self, key: str, value: Any, *, run: str, seq: int) -> Note: ...
    def list(self, prefix: str = "") -> list[Note]: ...
    def find(self, query: str) -> list[Note]: ...
    def delete(self, key: str) -> Note | None: ...  # the note removed, or None when there was none
    @property
    def version(self) -> int: ...


def _note(row: dict) -> Note:
    return Note(
        key=row["key"], value=json.loads(row["value"]), run=row["run"], seq=row["seq"], version=row["version"]
    )


@dataclass
class KhiveNoteStore:
    """A profile's notes in khive (ADR-0025 D6): the five methods of `NoteStore`, each one call of
    the binary. `find` folds ASCII case only, the store's `lower()`; `version` is the latest write's
    time, which rises with every put."""

    khive: Khive
    profile: str

    @property
    def version(self) -> int:
        return max((r["written"] for r in self._list("")), default=0)

    def _list(self, prefix: str) -> list[dict]:
        (got,) = self.khive.exec_sync(f"lion.note_list(profile={lit(self.profile)}, prefix={lit(prefix)})")
        return list(got["rows"])

    def get(self, key: str) -> Note | None:
        try:
            (got,) = self.khive.exec_sync(f"lion.note_get(profile={lit(self.profile)}, key={lit(key)})")
        except KhiveError as e:
            if e.kind == "not_found":
                return None
            raise
        return _note(got)

    def put(self, key: str, value: Any, *, run: str, seq: int) -> Note:
        if isinstance(seq, bool) or not isinstance(seq, int):
            raise TypeError(f"note {key!r}: seq is the record's integer sequence, not {seq!r}")
        # the value JSON carries whole, or nothing is written (ADR-0007 C7): a tuple would come back a
        # list, an int key a string, NaN not at all
        try:
            text = json.dumps(value, allow_nan=False)
            copy = json.loads(text)
        except (TypeError, ValueError, RecursionError) as e:
            raise ValueError(f"note {key!r}: a value JSON cannot carry whole: {e}") from None
        if copy != value:
            raise ValueError(f"note {key!r}: a value JSON cannot carry whole (a tuple, or a non-string key)")
        (got,) = self.khive.exec_sync(
            f"lion.note_put(profile={lit(self.profile)}, key={lit(key)}, value={lit(text)}, "
            f"run={lit(run)}, seq={seq})"
        )
        return _note(got)

    def list(self, prefix: str = "") -> list[Note]:
        return [_note(r) for r in self._list(prefix)]

    def find(self, query: str) -> list[Note]:
        if not query.strip():
            raise ValueError("note.find: a blank query would match every note; use note.list(prefix=...)")
        (got,) = self.khive.exec_sync(f"lion.note_find(profile={lit(self.profile)}, query={lit(query)})")
        return [_note(r) for r in got["rows"]]

    def delete(self, key: str) -> Note | None:
        try:
            (got,) = self.khive.exec_sync(f"lion.note_delete(profile={lit(self.profile)}, key={lit(key)})")
        except KhiveError as e:
            if e.kind == "not_found":
                return None
            raise
        return _note(got)


class NotePut(BaseModel):
    """Write a note under `key`, replacing the one there. A note outlives this run: write one when you
    have established something a later turn or a later run should not have to rediscover, a fact about
    the material, the plan, what is still unverified. A few lines each; write the same key again as it
    changes."""

    __spec_name__ = "note.put"
    key: str
    value: Any


class NoteList(BaseModel):
    """List your notes: key, size, version, which run wrote it. The prefix is an exact, case-sensitive
    start of the key, as a key is written."""

    __spec_name__ = "note.list"
    prefix: str = ""


class NoteFind(BaseModel):
    """Find notes whose key or content contains the query, case-insensitive; each hit carries a 120-char
    preview, size and version. A blank query is refused: list is for everything. To read a note whole,
    note.get(key)."""

    __spec_name__ = "note.find"
    query: str


class NoteGet(BaseModel):
    """Read one note whole: its value, version and the run that wrote it. The view budget is the only
    size control."""

    __spec_name__ = "note.get"
    key: str


class NoteDelete(BaseModel):
    """Delete one note by its exact key. Overwriting with an empty value keeps the key; this removes it."""

    __spec_name__ = "note.delete"
    key: str


class NoteRead(BaseModel):
    """Read one note of another profile whole: its value, version and the run that wrote it. Only a
    profile holding the note.read privilege may."""

    __spec_name__ = "note.read"
    profile: str
    key: str


SPECS = (NotePut, NoteList, NoteFind, NoteGet, NoteDelete, NoteRead)
COMMANDS = tuple(s.__spec_name__ for s in SPECS)  # what a profile names to hold the note commands


def _said(text: str) -> str:
    """A key or run id a note store supplied, as the notification writes it: a plain token as itself,
    anything else by its repr, so none breaks the line, reads as another entry, or runs past 60."""
    text = str.__str__(text)  # the plain string: a subclass's own formatting never runs
    shown = text if _TOKEN.fullmatch(text) else repr(text)
    return shown if len(shown) <= 60 else shown[:57] + "..."


def install(actor: Actor, notes: Callable[[str], NoteStore]) -> Callable[[str], NoteStore]:
    """Register the note commands on `actor` and the first-turn section naming the notes kept.
    `notes` gives a profile's store by profile name; each is made once. Returns the lookup, so the
    caller reads the same stores the commands write. An actor takes the commands once: a second call
    returns the lookup the first installed, and its `notes` is not used."""
    installed = getattr(actor, "_hub_notes", None)
    if installed is not None:
        return installed
    stores: dict[str, NoteStore] = {}

    def store_of(name: str) -> NoteStore:
        found = stores.get(name)
        if found is None:
            found = stores[name] = notes(Profile(name).name)
        return found

    async def put(req: NotePut, ctx: Context) -> str:
        n = store_of(ctx.profile.name).put(req.key, req.value, run=ctx.run.id, seq=ctx.run.record.seq)
        return f"wrote note {n.key!r} (version {n.version})"

    async def list_(req: NoteList, ctx: Context) -> list[dict]:
        return [
            {"key": n.key, "size": len(_text(n.value)), "run": n.run, "version": n.version}
            for n in store_of(ctx.profile.name).list(req.prefix)
        ]

    async def find(req: NoteFind, ctx: Context) -> list[dict]:
        return [
            {
                "key": n.key,
                "preview": (text := _text(n.value))[:120],
                "size": len(text),
                "run": n.run,
                "version": n.version,
            }
            for n in store_of(ctx.profile.name).find(req.query)
        ]

    async def get(req: NoteGet, ctx: Context) -> dict:
        n = store_of(ctx.profile.name).get(req.key)
        if n is None:
            raise KeyError(f"no note {req.key!r}; note.list(prefix=...) shows what there is")
        return {"key": n.key, "value": n.value, "run": n.run, "version": n.version}

    async def delete(req: NoteDelete, ctx: Context) -> str:
        n = store_of(ctx.profile.name).delete(req.key)
        if n is None:
            raise KeyError(f"no note {req.key!r}; nothing deleted")
        return f"deleted note {n.key!r} (version {n.version}, written by run {n.run})"

    async def read(req: NoteRead, ctx: Context) -> dict:
        name = Profile(req.profile).name  # a name a profile may have, or refused
        # the store kept under that name, or one made for this read alone: a read registers none
        kept = stores.get(name)
        n = (notes(name) if kept is None else kept).get(req.key)
        if n is None:
            raise KeyError(f"no note {req.key!r} in the notes of {req.profile}")
        return {"profile": req.profile, "key": n.key, "value": n.value, "run": n.run, "version": n.version}

    for handler in (
        Handler(NotePut, put),
        Handler(NoteList, list_),
        Handler(NoteFind, find),
        Handler(NoteGet, get),
        Handler(NoteDelete, delete),
        Handler(NoteRead, read, frozenset({"note.read"})),
    ):
        actor.register(handler)

    @actor.section
    def kept(run: Run) -> str | None:
        # the notes this profile already keeps, from earlier runs, named once on the first turn
        if run.turn != 1:
            return None
        try:
            found = sorted(store_of(run.profile.name).list(), key=lambda n: n.key)  # a store need not sort
            told = [f"{_said(n.key)} ({len(_text(n.value))} chars, run {_said(n.run)})" for n in found[:TOLD]]
        except Exception as e:  # a store that cannot be read is a line, not the run's end
            try:
                why = repr(f"{type(e).__name__}: {e}")[1:-1]  # escaped onto one line, unquoted
                why = why if len(why) <= 200 else why[:197] + "..."
            except Exception:  # an error that cannot be said is not said
                why = "an error that cannot be printed"
            return f"notes kept: unknown, the store could not be read: {why}"
        if not found:
            return None
        more = f", and {len(found) - TOLD} more" if len(found) > TOLD else ""
        return f"notes kept: {', '.join(told)}{more}"

    actor._hub_notes = store_of  # type: ignore[attr-defined]
    return store_of


def installed(actor: Actor) -> Callable[[str], NoteStore] | None:
    """The note lookup `install` put on `actor`, or None when the actor holds no note commands."""
    return getattr(actor, "_hub_notes", None)
