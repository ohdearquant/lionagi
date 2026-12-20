"""The stores that need no other program (lionagi ADR-0147 D2): one in memory, one in a SQLite file.
Each test runs against both. A run writes its rows and a second run replays them; a write retried
with the same content is the same write and one with other content is refused and writes nothing;
a flow's steps are rows of their own; and the SQLite store's rows outlive the store that wrote them."""

import ast
import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from lion1 import (
    Actor,
    Kind,
    MemoryStore,
    Profile,
    Reply,
    RunRequest,
    RunStore,
    SqliteStore,
    StoreError,
    Success,
)
from lion1.record import Record
from lion1.runstore import _TableStore, message_row
from tests.lionfake import LionKhive
from tests.test_actor import Done, scripted

__all__ = ()

TURNS = ("thinking about it", 'OUT{done: {summary: "read", files: []}}')


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "memory":
        yield MemoryStore()
        return
    with SqliteStore(tmp_path / "runs.db") as s:
        yield s


def a_run(store, **req):
    actor = Actor("clerk", store=store)
    turns = scripted(*TURNS)

    async def billed(messages):
        return Reply(await turns(messages), prompt_tokens=11, cost=0.001)

    req = RunRequest(inputs=("read the file",), emits=(Done,), max_turns=3, **req)
    return asyncio.run(actor.run(Profile("clerk"), req, billed))


def test_both_stores_are_run_stores(store):
    assert isinstance(store, RunStore)


def test_a_run_writes_its_rows_and_a_second_run_replays_them(store):
    run = a_run(store, trigger=("mail-1",))
    assert isinstance(run.outcome, Success)
    row = asyncio.run(store.result(run.id))
    assert (row["profile"], row["actor"], row["outcome"], row["turns"]) == ("clerk", "clerk", "success", 2)
    assert row["cost"] == pytest.approx(0.002) and row["ended"] is not None
    assert json.loads(row["trigger"]) == ["mail-1"] and row["continues"] is None
    assert json.loads(row["output"]) == {"done": {"summary": "read", "files": []}}
    rows = asyncio.run(store.messages(run.id))
    assert [r["seq"] for r in rows] == [e.seq for e in run.record]
    assert [r["role"] for r in rows] == [
        {"input": "user", "system": "system", "text": "assistant", "result": "tool"}[e.kind.value]
        for e in run.record
    ]
    assert [r["text"] for r in rows if r["role"] == "assistant"] == list(TURNS)
    # one call row per turn, closed ok with the reply's seq, the count and the price
    calls = asyncio.run(store.calls(run.id))
    assert [(c["turn"], c["attempt"], c["status"]) for c in calls] == [(1, 1, "ok"), (2, 1, "ok")]
    assert [c["reply_seq"] for c in calls] == [e.seq for e in run.record if e.kind is Kind.TEXT]
    assert all(c["tokens_in"] == 11 and c["cost"] == 0.001 and c["duration_ms"] >= 0 for c in calls)
    # a second run continues from the rows alone, and writes only its own entries
    history = asyncio.run(store.history(run.id))
    assert [(e.kind, e.content) for e in history] == [(e.kind, e.content) for e in run.record]
    again = a_run(store, history=history, continues=run.id)
    assert isinstance(again.outcome, Success) and len(again.record) == 2 * len(run.record)
    assert asyncio.run(store.result(again.id))["continues"] == run.id
    own = [e.seq for e in again.record][len(history) :]
    assert [r["seq"] for r in asyncio.run(store.messages(again.id))] == own
    # the chain replays oldest first
    chained = asyncio.run(store.history(again.id))
    assert [e.content for e in chained] == [e.content for e in again.record]


def test_the_stores_write_the_rows_the_khive_store_writes():
    """One scripted run through each store: the same message rows and the same replay, so a run moves
    between stores without changing what it records."""
    from hub.store import Store

    got = {}
    with SqliteStore(":memory:") as sqlite:
        stores = {"memory": MemoryStore(), "sqlite": sqlite, "khive": Store(LionKhive())}
        for name, s in stores.items():
            run = a_run(s)
            rows = asyncio.run(s.messages(run.id))
            cols = ("seq", "role", "kind", "text", "raw", "turn", "alias", "directive")
            got[name] = (
                [tuple(r[c] for c in cols) for r in rows],
                [(e.kind, e.content) for e in asyncio.run(s.history(run.id))],
            )
    assert got["memory"] == got["sqlite"] == got["khive"]


def test_an_actor_built_without_a_store_keeps_its_runs_in_a_store_in_memory():
    actor = Actor("no-store")
    assert isinstance(actor.store, MemoryStore)
    req = RunRequest(inputs=("read the file",), emits=(Done,), max_turns=3)
    run = asyncio.run(actor.run(Profile("clerk"), req, scripted(*TURNS)))
    assert isinstance(run.outcome, Success)
    assert asyncio.run(actor.store.result(run.id))["outcome"] == "success"


def test_the_table_store_gives_no_transaction_of_its_own():
    # the protocol over the four tables is shared; each store brings the transaction it runs on
    with pytest.raises(NotImplementedError):
        asyncio.run(_TableStore()._tx(lambda rows: None, write=False))


def test_rows_in_a_sqlite_file_outlive_the_store_that_wrote_them(tmp_path):
    path = tmp_path / "runs.db"
    with SqliteStore(path) as first:
        run = a_run(first)
    with SqliteStore(path) as second:
        history = asyncio.run(second.history(run.id))
        assert [e.content for e in history] == [e.content for e in run.record]
        again = a_run(second, history=history, continues=run.id)
        assert isinstance(again.outcome, Success)


def test_a_disconnected_sqlite_store_refuses_and_says_so(tmp_path):
    s = SqliteStore(tmp_path / "runs.db")
    s.disconnect()
    s.disconnect()  # again: nothing to close
    with pytest.raises(StoreError, match="disconnected") as e:
        asyncio.run(s.result("any"))
    assert e.value.kind == "invalid"


def test_history_of_a_run_not_held_or_a_chain_that_loops_is_refused(store):
    with pytest.raises(StoreError) as e:
        asyncio.run(store.history("gone"))
    assert e.value.kind == "not_found"
    with pytest.raises(StoreError) as e:
        asyncio.run(store.result("gone"))
    assert e.value.kind == "not_found"
    # two flows' rows naming each other as what they continue: a chain with no start
    a, b = fake_run("loop-a"), fake_run("loop-b")
    asyncio.run(store.open(a, continues="loop-b"))
    asyncio.run(store.open(b, continues="loop-a"))
    with pytest.raises(StoreError, match="continues itself") as e:
        asyncio.run(store.history("loop-a"))
    assert e.value.kind == "invalid"


def fake_run(run_id: str, *texts: str, profile: str = "clerk"):
    """The parts of a run a store reads, with a record of `texts` as inputs."""
    record = Record(run_id)
    for t in texts:
        record.append(Kind.INPUT, t)
    return SimpleNamespace(
        id=run_id,
        actor=SimpleNamespace(name="clerk"),
        profile=SimpleNamespace(name=profile),
        request=SimpleNamespace(history=()),
        bounds={"max_turns": 3},
        record=record,
        store_flushed=0,
        store_call_started=0.0,
        outcome=None,
        output=None,
        cost=0.0,
        turn=0,
    )


def test_a_write_before_its_run_is_open_is_refused(store):
    run = fake_run("early", "hello")
    with pytest.raises(StoreError) as e:
        asyncio.run(store.flush(run))
    assert e.value.kind == "not_found"
    with pytest.raises(StoreError) as e:
        asyncio.run(store.call_open(run, 1, "m", []))
    assert e.value.kind == "not_found"


def test_opening_again_is_the_same_write_and_another_run_under_its_id_is_refused(store):
    run = fake_run("r1")
    asyncio.run(store.open(run, trigger=["t"]))
    asyncio.run(store.open(run, trigger=["t"]))  # a retry: the same write
    other = fake_run("r1", profile="writer")
    with pytest.raises(StoreError, match="profile") as e:
        asyncio.run(store.open(other, trigger=["t"]))
    assert e.value.kind == "conflict"
    assert asyncio.run(store.result("r1"))["profile"] == "clerk"


def test_a_flush_retried_writes_nothing_twice_and_one_with_other_content_writes_nothing(store):
    run = fake_run("r2", "one", "two")
    asyncio.run(store.open(run))
    assert asyncio.run(store.flush(run)) == 2
    assert asyncio.run(store.flush(run)) == 0  # nothing new
    run.store_flushed = 0  # as after a flush whose answer was lost: the rows it sent stand
    assert asyncio.run(store.flush(run)) == 0
    # the same id, a record that differs at seq 1 and goes on past it: refused whole
    other = fake_run("r2", "one", "TWO", "three")
    with pytest.raises(StoreError, match="seq 1") as e:
        asyncio.run(store.flush(other))
    assert e.value.kind == "conflict"
    assert [r["text"] for r in asyncio.run(store.messages("r2"))] == ["one", "two"]  # no seq 2 written
    assert other.store_flushed == 0  # the refused flush moved nothing


def test_a_flush_takes_only_the_entries_there_when_it_began(store):
    run = fake_run("r3", "one")
    asyncio.run(store.open(run))

    async def flush_while_appending():
        flushing = asyncio.ensure_future(store.flush(run))
        run.record.append(Kind.INPUT, "two")  # lands while the flush is out
        await flushing

    asyncio.run(flush_while_appending())
    assert run.store_flushed in (1, 2)
    asyncio.run(store.flush(run))
    assert [r["text"] for r in asyncio.run(store.messages("r3"))] == ["one", "two"]


def test_a_call_is_keyed_by_run_turn_and_attempt(store):
    run = fake_run("r4", "q")
    asyncio.run(store.open(run))
    asyncio.run(store.flush(run))
    first = asyncio.run(store.call_open(run, 1, "m", []))
    assert first == "r4:1:1"
    assert asyncio.run(store.call_open(run, 1, "m", [])) == first  # still open: the same write
    asyncio.run(store.call_close(run, first, status="cut"))
    asyncio.run(store.call_close(run, first, status="cut"))  # a retry: the same write
    with pytest.raises(StoreError) as e:
        asyncio.run(store.call_close(run, first, status="failed", error="late"))
    assert e.value.kind == "conflict"
    second = asyncio.run(store.call_open(run, 1, "m", []))  # the turn's call again, after the first closed
    assert second == "r4:1:2"
    calls = asyncio.run(store.calls("r4"))
    assert [(c["attempt"], c["status"]) for c in calls] == [(1, "cut"), (2, "open")]


def test_a_call_close_that_names_no_call_or_says_nothing_true_is_refused(store):
    run = fake_run("r5", "q")
    asyncio.run(store.open(run))
    call = asyncio.run(store.call_open(run, 1, "m", []))
    with pytest.raises(StoreError) as e:
        asyncio.run(store.call_close(run, "r5:9:1", status="cut"))
    assert e.value.kind == "not_found"
    with pytest.raises(StoreError) as e:
        asyncio.run(store.call_close(fake_run("r6"), call, status="cut"))  # another run's call
    assert e.value.kind == "not_found"
    with pytest.raises(StoreError, match="reply") as e:
        asyncio.run(store.call_close(run, call, status="ok"))
    assert e.value.kind == "invalid"
    with pytest.raises(ValueError, match="call status"):
        asyncio.run(store.call_close(run, call, status="done"))
    assert asyncio.run(store.calls("r5"))[0]["status"] == "open"


def test_closing_again_is_the_same_write_and_another_outcome_is_refused(store):
    run = fake_run("r7", "q")
    asyncio.run(store.open(run))
    run.outcome, run.turn = Success(output={}), 1
    asyncio.run(store.close(run))
    asyncio.run(store.close(run))
    run.turn = 2
    with pytest.raises(StoreError, match="turns") as e:
        asyncio.run(store.close(run))
    assert e.value.kind == "conflict"
    assert asyncio.run(store.result("r7"))["turns"] == 1
    with pytest.raises(StoreError) as e:
        asyncio.run(store.close_flow("never-opened", "success", None))
    assert e.value.kind == "not_found"


def test_a_step_held_by_another_run_is_refused_and_the_run_is_not_opened(store):
    step = {"flow_run_id": "f1", "idx": 0, "name": "plan", "inputs_from": None}
    asyncio.run(store.open(fake_run("s1"), step=step))
    asyncio.run(store.open(fake_run("s1"), step=step))  # a retry: the same write
    with pytest.raises(StoreError, match="step 0 of flow f1 is held with another run_id") as e:
        asyncio.run(store.open(fake_run("s2"), step=step))
    assert e.value.kind == "conflict"
    assert [s["run_id"] for s in asyncio.run(store.steps("f1"))] == ["s1"]
    with pytest.raises(StoreError) as e:
        asyncio.run(store.result("s2"))  # one write: the refused step took its run with it
    assert e.value.kind == "not_found"


def test_history_passes_over_a_row_that_is_not_an_entry(store):
    # a SQLite file another program shares may hold rows of a kind of its own (a usage row): history
    # reads the record's entries and leaves the rest
    run = fake_run("h1", "one")
    asyncio.run(store.open(run))
    asyncio.run(store.flush(run))
    row = message_row(run.record.entries[0])
    other = {**row, "session_id": "h1", "seq": 1, "raw": json.dumps({"kind": "USAGE"}), "created": 0}
    asyncio.run(store._tx(lambda t: t.put_message(other), write=True))
    assert len(asyncio.run(store.messages("h1"))) == 2
    assert [e.content for e in asyncio.run(store.history("h1"))] == ["one"]


def test_a_flows_steps_are_rows_closed_with_their_runs(store):
    from hub.flow import Flow, Step, run_flow

    @asynccontextmanager
    async def cast(name):
        yield Actor("flow-clerk", store=store), Profile(name), scripted('OUT{result: "done"}')

    flow = Flow(
        "two",
        (
            Step("plan", "writer", "plan {topic}"),
            Step("fan", "writer", "do {item} after {plan.text}", "items"),
        ),
        "fan",
    )
    ended = asyncio.run(run_flow(store, flow, {"topic": "tea", "items": '["a", "b"]'}, cast))
    assert ended.outcome == "success"
    steps = asyncio.run(store.steps(ended.id))
    assert [
        (s["idx"], s["name"], s["profile"], s["outcome"], json.loads(s["inputs_from"])) for s in steps
    ] == [
        (0, "plan", "writer", "success", []),
        (1, "fan[0]", "writer", "success", ["plan"]),
        (2, "fan[1]", "writer", "success", ["plan"]),
    ]
    for s in steps:
        row = asyncio.run(store.result(s["run_id"]))
        assert row["outcome"] == "success" and json.loads(row["trigger"]) == [ended.id]
    texts = [m["text"] for m in asyncio.run(store.messages(steps[2]["run_id"])) if m["role"] == "user"]
    assert texts == ['do b after OUT{result: "done"}']
    flow_row = asyncio.run(store.result(ended.id))
    assert (flow_row["profile"], flow_row["outcome"], flow_row["turns"]) == ("flow:two", "success", 0)
    assert json.loads(flow_row["output"]) == [{"result": "done"}, {"result": "done"}]
    with pytest.raises(StoreError) as e:
        asyncio.run(store.close_flow(ended.id, "finished", None))
    assert e.value.kind == "invalid"


def test_a_message_row_is_the_entry_whole():
    record = Record("r")
    e = record.append(Kind.TEXT, "hi", turn=2, alias="a")
    row = message_row(e)
    assert (row["seq"], row["role"], row["kind"], row["text"], row["turn"], row["alias"]) == (
        0,
        "assistant",
        "text",
        "hi",
        2,
        "a",
    )
    assert json.loads(row["raw"])["content"] == "hi" and row["directive"] is None


def test_a_store_error_names_one_kind_of_its_set():
    assert StoreError("gone", "not_found").kind == "not_found"
    assert StoreError("bad").kind == "invalid"
    with pytest.raises(ValueError, match="not one of not_found, conflict, invalid"):
        StoreError("x", "missing")


_PROBE = """\
import importlib, pkgutil, sys
import lion1
names = sorted(m.name for m in pkgutil.iter_modules(lion1.__path__))
for name in names:
    importlib.import_module("lion1." + name)
print(names)
print(sorted(n for n in sys.modules if n == "hub" or n.startswith("hub.") or "khive" in n))
"""


def test_the_runtime_imports_with_its_own_source_alone_and_loads_nothing_of_khive():
    # lionagi ADR-0147 D2: no module of the runtime reaches khive or the hub; a khive store is an
    # adapter the host installs. Only the runtime's source is on the path, so a module that imported
    # the hub would fail to import here, and one that loaded khive by another name is listed.
    src = Path(__file__).resolve().parent.parent / "src"
    env = {**os.environ, "PYTHONPATH": str(src)}
    done = subprocess.run([sys.executable, "-c", _PROBE], capture_output=True, text=True, cwd=src, env=env)
    assert done.returncode == 0, done.stderr
    names, loaded = done.stdout.splitlines()
    assert "'actor'" in names and "'runstore'" in names  # the probe walked the runtime
    assert "'khive'" not in names and "'store'" not in names
    assert loaded == "[]"


def _khive_imports(source: str) -> list[str]:
    """Every module an import statement of `source` names, at any depth, that is the hub or khive."""
    named: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            named += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            named.append(node.module or "")
            if node.level:  # `from . import khive` names the module among what it imports
                named += [a.name for a in node.names]
    return [n for n in named if n == "hub" or n.startswith("hub.") or "khive" in n]


def test_no_import_statement_of_the_runtime_names_khive_or_the_hub_however_deep():
    # the probe above sees what importing loads; an import in a function body runs only when it is
    # called, so the source's every import statement is read as well
    planted = "def later():\n    if True:\n        from hub import notes\n        from . import khive\n"
    assert _khive_imports(planted) == ["hub", "khive"]  # the reading finds one at any depth
    files = sorted((Path(__file__).resolve().parent.parent / "src" / "lion1").rglob("*.py"))
    assert {"actor.py", "runstore.py"} <= {f.name for f in files}
    assert {f.name: _khive_imports(f.read_text()) for f in files} == {f.name: [] for f in files}
