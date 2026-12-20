"""Notes that outlive a run, and a view the model curates without touching the record.

The runtime keeps no notes; a host offers them as commands (lionagi ADR-0147 D3). Here the hub's
note commands are installed on the actor, each profile's notes kept in the same khive store as its
runs, and each note carries which run and sequence wrote it. A second run of the same profile is told
on its first turn which notes it already keeps, and reads them back.
`context.hide` and `context.summarize` change what the model sees, never what the record holds:
hidden entries keep their names and resolve, and `context.show` brings them back. The model carries
its big picture in notes and its details behind pointers. Scripted backend; runs offline.

    cd lion1 && uv run python examples/notes_and_context.py
"""

from __future__ import annotations

import asyncio
import atexit
import shutil
import tempfile
from pathlib import Path

from pydantic import BaseModel

from hub.khive import Khive
from hub.notes import KhiveNoteStore, install
from hub.store import Store
from lion1 import Actor, Context, Kind, Profile, RunRequest, fold

root = Path(tempfile.mkdtemp())
atexit.register(shutil.rmtree, root, ignore_errors=True)  # the scratch goes with the process
(root / "spec.md").write_text("# spec\n\nthe port is 8080 and the workers are 4\n" * 20)


class ReadFile(BaseModel):
    """Read a file in the working directory."""

    path: str


def scripted(*turns):
    it = iter(turns)

    async def backend(messages):
        return next(it)

    return backend


def names_in_view(run):
    return [v.entry.name for v in fold(run.record) if not v.hidden]


def a_store() -> Store:
    """The store the run's rows go to: the khive binary, as the actor of a scratch directory."""
    scratch = Path(tempfile.mkdtemp())
    atexit.register(shutil.rmtree, scratch, ignore_errors=True)  # the scratch goes with the process
    (scratch / ".khive").mkdir()
    (scratch / ".khive" / "config.toml").write_text(
        # the actor, and the lion pack's tables routed to their own file beside a main store (the
        # store refuses a config that would put them in the default one under the home directory)
        '[actor]\nid = "example"\n'
        f'\n[[backends]]\nname = "main"\npath = "{scratch / ".khive" / "main.db"}"\n'
        f'\n[[backends]]\nname = "lion"\npath = "{scratch / ".khive" / "lion.db"}"\n'
        '\n[packs.lion]\nbackend = "lion"\n'
    )
    return Store(Khive(scratch, "example"))


async def main() -> None:
    store = a_store()
    actor = Actor("clerk", privileges={"fs"}, store=store)
    notes = install(actor, lambda name: KhiveNoteStore(store.khive, name))  # the host's note commands
    clerk = Profile("clerk", privileges=frozenset({"fs"}))

    @actor.handler(ReadFile, requires={"fs"})
    async def read_file(req: ReadFile, ctx: Context) -> str:
        return (root / req.path).read_text()

    print("=== run 1: read, take a note, hide the big result, summarize a span")
    first = await actor.run(
        clerk,
        RunRequest(inputs=("what port does the spec name?",), max_turns=4),
        scripted(
            '<lact f1>read_file(path="spec.md")</lact>',
            '<lact p1>note.put(key="port", value="the spec names port 8080; workers 4")</lact>\n'
            '<lact h1>context.hide(refs=["f1"])</lact>',
            '<lact s1>context.summarize(refs=["_m2", "_r3", "_m5"], text="read spec.md; port noted")</lact>',
            "done",
        ),
    )
    print("in view at the end:", names_in_view(first))
    print("f1 still resolves:", len(first.resolve("f1")), "characters")
    print("p1 told the model:", first.resolve("p1"))

    print("\n=== run 2, same profile: told the note is kept, then reads it")
    second = await actor.run(
        clerk,
        RunRequest(inputs=("what did you learn last time?",), max_turns=3),
        scripted(
            "<lact l1>note.list()</lact>",
            '<lact g1>note.get(key="port")</lact>',
            "done",
        ),
    )
    told = [ln for e in second.record if e.kind is Kind.SYSTEM for ln in str(e.content).splitlines()]
    print("the first turn was told:", [ln for ln in told if ln.startswith("notes kept:")][0])
    for e in second.record:
        if e.kind is Kind.RESULT:
            print(f"  [{e.name} {e.alias}] {e.content.preview(120)}")
    note = notes(clerk.name).get("port")
    print(
        f"\nstore: {note.key} = {note.value!r}, written by run {note.run} at seq {note.seq}, v{note.version}"
    )
    print("store:", [n.key for n in notes(clerk.name).list()])


if __name__ == "__main__":
    asyncio.run(main())
