"""The stores that need no other program (lionagi ADR-0147 D2): one in memory, one in a SQLite file.
Each test runs against both. A run writes its rows and a second run replays them; a write retried
with the same content is the same write and one with other content is refused and writes nothing;
a flow's steps are rows of their own; and the SQLite store's rows outlive the store that wrote them."""

import asyncio
import json
import os
import sqlite3
import stat
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from lionagi.runtime import (
    Actor,
    Exhausted,
    InMemoryRunStore,
    Kind,
    Profile,
    Reply,
    RunRequest,
    RunStore,
    SqliteStore,
    StoreError,
    Success,
    runstore,
)
from lionagi.runtime.record import Record
from lionagi.runtime.runstore import _TableStore, message_row
from tests.runtime.test_actor import Done, scripted

__all__ = ()

TURNS = ("thinking about it", 'OUT{done: {summary: "read", files: []}}')


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "memory":
        yield InMemoryRunStore()
        return
    with SqliteStore(tmp_path / "runs.db") as s:
        yield s


def a_run(store, costs=(0.001, 0.001), **req):
    actor = Actor("clerk", store=store)
    turns, each = scripted(*TURNS), iter(costs)

    async def billed(messages):
        return Reply(await turns(messages), prompt_tokens=11, cost=next(each))

    req = RunRequest(inputs=("read the file",), emits=(Done,), max_turns=3, **req)
    return asyncio.run(actor.run(Profile("clerk"), req, billed))


def test_both_stores_are_run_stores(store):
    assert isinstance(store, RunStore)


def test_a_run_writes_its_rows_and_a_second_run_replays_them(store):
    run = a_run(store, trigger=("mail-1",))
    assert isinstance(run.outcome, Success)
    row = asyncio.run(store.result(run.id))
    assert (row["profile"], row["actor"], row["outcome"], row["turns"]) == (
        "clerk",
        "clerk",
        "success",
        2,
    )
    assert row["cost"] == pytest.approx(0.002) and row["ended"] is not None
    assert json.loads(row["trigger"]) == ["mail-1"] and row["replays"] is None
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
    # a second run goes on from the rows alone, and writes only its own entries
    history = asyncio.run(store.history(run.id))
    assert [(e.kind, e.content) for e in history] == [(e.kind, e.content) for e in run.record]
    again = a_run(store, history=history, replays=run.id)
    assert isinstance(again.outcome, Success) and len(again.record) == 2 * len(run.record)
    row = asyncio.run(store.result(again.id))
    assert (row["replays"], row["replayed"]) == (run.id, len(history))
    own = [e.seq for e in again.record][len(history) :]
    assert [r["seq"] for r in asyncio.run(store.messages(again.id))] == own
    # the chain replays oldest first
    chained = asyncio.run(store.history(again.id))
    assert [e.content for e in chained] == [e.content for e in again.record]


def test_the_two_stores_write_the_same_rows():
    """One scripted run through each store: the same message rows and the same replay, so a run moves
    between stores without changing what it records."""
    got = {}
    with SqliteStore(":memory:") as sqlite:
        stores = {"memory": InMemoryRunStore(), "sqlite": sqlite}
        for name, s in stores.items():
            run = a_run(s)
            rows = asyncio.run(s.messages(run.id))
            cols = ("seq", "role", "kind", "text", "raw", "turn", "alias", "directive")
            got[name] = (
                [tuple(r[c] for c in cols) for r in rows],
                [(e.kind, e.content) for e in asyncio.run(s.history(run.id))],
            )
    assert got["memory"] == got["sqlite"]


def test_an_actor_built_without_a_store_keeps_its_runs_in_a_store_in_memory():
    actor = Actor("no-store")
    assert isinstance(actor.store, InMemoryRunStore)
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
        again = a_run(second, history=history, replays=run.id)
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
    # two rows naming each other as what they replay, which no run writes: a chain with no start
    for name, other in (("loop-a", "loop-b"), ("loop-b", "loop-a")):
        asyncio.run(store.open(fake_run(name)))
        cols = {"replays": other, "replayed": 1}
        asyncio.run(store._tx(lambda t, name=name, cols=cols: t.set_run(name, cols), write=True))
    with pytest.raises(StoreError, match="replays itself") as e:
        asyncio.run(store.history("loop-a"))
    assert e.value.kind == "invalid"


@pytest.mark.parametrize(
    ("costs", "kept"),
    [
        ((None, None), None),
        ((0.0, None), None),
        ((0.25, None), 0.25),
        ((None, 0.25), 0.25),
        ((0.0, 0.0), 0.0),
    ],
)
def test_a_runs_row_keeps_the_cost_that_is_known_and_no_zero_for_a_call_nobody_priced(
    store, costs, kept
):
    run = a_run(store, costs)
    assert isinstance(run.outcome, Success)
    assert asyncio.run(store.result(run.id))["cost"] == kept
    # the calls' rows say which gave none
    assert [c["cost"] for c in asyncio.run(store.calls(run.id))] == list(costs)


def test_a_run_that_made_no_call_cost_nothing(store):
    run = a_run(store, (), cost_budget=0)
    assert run.outcome == Exhausted(0, "cost")
    assert asyncio.run(store.calls(run.id)) == []
    assert asyncio.run(store.result(run.id))["cost"] == 0.0


def test_a_malformed_cost_reaches_no_row_and_the_run_still_closes(store):
    run = a_run(store, (0.25, Decimal("0.25")))
    row = asyncio.run(store.result(run.id))
    assert (row["outcome"], row["cost"]) == ("success", None)
    assert [c["cost"] for c in asyncio.run(store.calls(run.id))] == [0.25, None]


def fake_run(run_id: str, *texts: str, profile: str = "clerk"):
    """The parts of a run a store reads, with a record of `texts` as inputs."""
    record = Record(run_id)
    for t in texts:
        record.append(Kind.INPUT, t)
    return SimpleNamespace(
        id=run_id,
        actor=SimpleNamespace(name="clerk"),
        profile=SimpleNamespace(name=profile),
        bounds={"max_turns": 3},
        record=record,
        replays=None,
        replayed=0,
        store_flushed=0,
        store_call_started=0.0,
        outcome=None,
        output=None,
        ending=None,
        error=None,
        cost=0.0,
        unpriced=0,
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
    assert [r["text"] for r in asyncio.run(store.messages("r2"))] == [
        "one",
        "two",
    ]  # no seq 2 written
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
    second = asyncio.run(
        store.call_open(run, 1, "m", [])
    )  # the turn's call again, after the first closed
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
    other = {
        **row,
        "session_id": "h1",
        "seq": 1,
        "raw": json.dumps({"kind": "USAGE"}),
        "created": 0,
    }
    asyncio.run(store._tx(lambda t: t.put_message(other), write=True))
    assert len(asyncio.run(store.messages("h1"))) == 2
    assert [e.content for e in asyncio.run(store.history("h1"))] == ["one"]


def test_a_flows_steps_are_rows_closed_with_their_runs(store):
    from lionagi.runtime.flow import Flow, Step, run_flow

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
        (s["idx"], s["name"], s["profile"], s["outcome"], json.loads(s["inputs_from"]))
        for s in steps
    ] == [
        (0, "plan", "writer", "success", []),
        (1, "fan[0]", "writer", "success", ["plan"]),
        (2, "fan[1]", "writer", "success", ["plan"]),
    ]
    for s in steps:
        row = asyncio.run(store.result(s["run_id"]))
        assert row["outcome"] == "success" and json.loads(row["trigger"]) == [ended.id]
    texts = [
        m["text"] for m in asyncio.run(store.messages(steps[2]["run_id"])) if m["role"] == "user"
    ]
    assert texts == ['do b after OUT{result: "done"}']
    flow_row = asyncio.run(store.result(ended.id))
    assert (flow_row["profile"], flow_row["outcome"], flow_row["turns"]) == (
        "flow:two",
        "success",
        0,
    )
    assert json.loads(flow_row["output"]) == [{"result": "done"}, {"result": "done"}]
    with pytest.raises(StoreError) as e:
        asyncio.run(store.close_flow(ended.id, "finished", None))
    assert e.value.kind == "invalid"


@pytest.fixture
def five(store, monkeypatch):
    """Runs `a` to `e`, of two actors, opened in that order and stamped 1000, 2000, 2000, 2000 and 1500 ms."""
    for name, at in zip("abcde", (1000, 2000, 2000, 2000, 1500), strict=True):
        monkeypatch.setattr(runstore, "_now", lambda at=at: at)
        run = fake_run(name)
        run.actor.name = "clerk" if name in "ace" else "writer"
        asyncio.run(store.open(run))
    return store


def listed(store, **asked):
    return "".join(row["id"] for row in asyncio.run(store.runs(**asked)))


def test_the_runs_of_a_store_are_listed_from_the_newest_on(five):
    assert listed(five) == "edcba"
    assert asyncio.run(five.runs())[0] == asyncio.run(five.result("e"))
    assert listed(five, actor="clerk") == "eca" and listed(five, actor="nobody") == ""
    assert listed(five, since=datetime.fromtimestamp(1.5, UTC)) == "edcb"
    assert listed(five, since=datetime.fromtimestamp(1.5)) == "edcb"  # the machine's own time
    # a time within the millisecond of `e`, which may have started after it: it is given
    assert listed(five, since=datetime.fromtimestamp(1.5004, UTC)) == "edcb"
    assert listed(five, since=datetime.fromtimestamp(1.501, UTC), actor="clerk") == "c"


def test_a_run_opened_meanwhile_is_in_no_page_that_follows(five, monkeypatch):
    assert listed(five, limit=2) == "ed"
    # stamped before any run of that page: the clock went back, or another open took its time first
    monkeypatch.setattr(runstore, "_now", lambda: 1200)
    asyncio.run(five.open_flow("f", "late", "clerk"))
    assert listed(five, limit=2, before="d") == "cb"
    assert listed(five, limit=2, before="b") == "a"
    assert listed(five, before="a") == ""
    assert listed(five, before="e", actor="clerk", limit=1) == "c"
    assert listed(five, limit=1) == "f"


def test_a_page_of_no_runs_or_from_a_run_not_held_is_refused(five):
    with pytest.raises(ValueError, match="one or more, not 0"):
        listed(five, limit=0)
    with pytest.raises(StoreError, match="gone") as e:
        listed(five, before="gone")
    assert e.value.kind == "not_found"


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


def test_a_sqlite_file_that_takes_no_write_is_unavailable_until_it_does(tmp_path):
    path = tmp_path / "runs.db"
    with SqliteStore(path) as s, closing(sqlite3.connect(path, isolation_level=None)) as other:
        s._conn.execute("PRAGMA busy_timeout=1")
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(StoreError, match="runs.db: database is locked") as e:
            asyncio.run(s.open_flow("f", "locked", "clerk"))
        assert e.value.kind == "unavailable"
        assert isinstance(e.value.__cause__, sqlite3.OperationalError)
        other.execute("ROLLBACK")
        asyncio.run(s.open_flow("f", "free", "clerk"))

        s._conn.execute("PRAGMA max_page_count=1")  # no page more than it has
        with pytest.raises(StoreError, match="full") as e:
            asyncio.run(s.open_flow("g", "x" * 100_000, "clerk"))
        assert e.value.kind == "unavailable"
        s._conn.execute("PRAGMA max_page_count=100000")
        asyncio.run(s.open_flow("g", "room again", "clerk"))
        assert asyncio.run(s.result("f"))["profile"] == "flow:free"
        assert asyncio.run(s.result("g"))["profile"] == "flow:room again"


def test_a_sqlite_file_that_ends_no_transaction_is_unavailable(tmp_path):
    class Stuck:
        in_transaction = True

        def execute(self, sql, *args):
            if sql == "ROLLBACK":
                raise sqlite3.OperationalError("disk I/O error")
            return conn.execute(sql, *args)

    with SqliteStore(tmp_path / "runs.db") as s:
        conn, s._conn = s._conn, Stuck()
        with pytest.raises(StoreError, match="disk I/O error") as e:
            asyncio.run(s.close_flow("none", "success", None))  # refused, and then not rolled back
        s._conn = conn
        assert e.value.kind == "unavailable"
        assert isinstance(e.value.__cause__, StoreError) and e.value.__cause__.kind == "not_found"


HALF = "cut \ud83d"  # a text that ends in the middle of an emoji


def test_a_text_that_holds_half_a_character_is_kept_and_read_back(store):
    actor, seen = Actor("clerk", store=store), []

    def model(messages):
        seen.append([m.content for m in messages])
        return (
            "\ud83d\ude00 " + HALF if len(seen) == 1 else 'OUT{done: {summary: "read", files: []}}'
        )

    request = RunRequest(inputs=(HALF,), emits=(Done,), max_turns=3)
    run = asyncio.run(actor.run(Profile("clerk"), request, model))
    assert isinstance(run.outcome, Success)
    assert "[_in0] cut \ufffd" in seen[0] and "\U0001f600 cut \ufffd" in seen[1]
    "".join(text for call in seen for text in call).encode()
    rows = asyncio.run(store.messages(run.id))
    assert [r["text"] for r in rows if r["role"] != "system"][:2] == [
        "cut \ufffd",
        "\U0001f600 cut \ufffd",
    ]
    run.store_flushed = 0  # the same write again
    assert asyncio.run(store.flush(run)) == 0
    history = asyncio.run(store.history(run.id))
    assert [e.content for e in history] == [e.content for e in run.record]


def test_an_error_that_holds_half_a_character_closes_its_call_its_run_and_its_flow(store):
    def model(messages):
        raise RuntimeError(HALF)

    actor, opened = Actor("clerk", store=store), []
    actor.bus.subscribe("run.started", lambda event: opened.append(event.payload["run"]))
    with pytest.raises(RuntimeError):
        asyncio.run(actor.run(Profile("clerk"), RunRequest(inputs=("go",), emits=(Done,)), model))
    row = asyncio.run(store.result(opened[0]))
    assert (row["outcome"], row["error"]) == ("failed", "RuntimeError: cut \ufffd")
    (call,) = asyncio.run(store.calls(opened[0]))
    assert (call["status"], call["error"]) == ("failed", "RuntimeError: cut \ufffd")
    asyncio.run(store.open_flow("f", "flow", "clerk"))
    for _ in range(2):  # and the same write again
        asyncio.run(store.close_flow("f", "failed", None, error=HALF))
    assert asyncio.run(store.result("f"))["error"] == "cut \ufffd"


@pytest.fixture
def open_to_all():
    """A process whose new files every user may read and write."""
    before = os.umask(0)
    yield
    os.umask(before)


async def test_a_file_the_store_makes_is_its_owners_alone(tmp_path, open_to_all):
    with SqliteStore(tmp_path / "runs.db") as s:
        await s.open_flow("f", "f", "flow")
        modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in tmp_path.iterdir()}
    assert modes == dict.fromkeys(("runs.db", "runs.db-wal", "runs.db-shm"), 0o600)


def test_a_file_made_through_a_link_is_its_owners_alone(tmp_path, open_to_all):
    (tmp_path / "runs.db").symlink_to("there.db")  # which is not there yet
    with SqliteStore(tmp_path / "runs.db"):
        assert stat.S_IMODE((tmp_path / "there.db").stat().st_mode) == 0o600


def test_a_file_that_is_there_keeps_its_permissions(tmp_path):
    path = tmp_path / "runs.db"
    path.touch()
    path.chmod(0o640)
    with SqliteStore(path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_a_place_that_can_hold_no_file_is_refused_by_sqlite(tmp_path):
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        SqliteStore(tmp_path / "missing" / "runs.db")
