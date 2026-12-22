"""The flow driver (ADR-0156 D5): a flow file read whole, every name its templates read checked before
any row is written, its steps run in order and a fanout's items together, the first step that does not
succeed stopping it, and an interrupt in the flow's open or close carried or cut as the store allows."""

import asyncio
import json
import re
from contextlib import asynccontextmanager

import pytest

from lionagi.runtime import Actor, MemoryStore, Profile, StoreError
from lionagi.runtime.checkpoint import row_json
from lionagi.runtime.flow import Flow, FlowError, Step, flow_from, read, render, run_flow
from tests.runtime.test_actor import scripted

__all__ = ()

DONE = 'OUT{result: "done"}'

TWO = """
[flow.two]
output = "write"
parallel = 2

[[flow.two.step]]
name = "plan"
profile = "writer"
say = "plan {topic}"

[[flow.two.step]]
name = "write"
profile = "writer"
say = "write {plan.text}"
"""

STEP = '[[flow.f.step]]\nname = "a"\nprofile = "p"\nsay = "x"\n'


def test_a_flow_file_gives_its_steps_its_output_and_its_width(tmp_path):
    (tmp_path / "flows.toml").write_text(TWO)
    assert flow_from(tmp_path, "two") == Flow(
        "two",
        (Step("plan", "writer", "plan {topic}"), Step("write", "writer", "write {plan.text}")),
        "write",
        2,
    )


def test_a_flows_output_is_its_last_step_and_its_width_four_unless_it_says(tmp_path):
    (tmp_path / "flows.toml").write_text(STEP + STEP.replace('"a"', '"b"') + 'each = "xs"\n')
    flow = flow_from(tmp_path, "f")
    assert (flow.output, flow.parallel, flow.steps[1].each) == ("b", 4, "xs")


@pytest.mark.parametrize(
    ("text", "said"),
    [
        (None, r"flows\.toml: no flow file$"),
        ("[flow", r"flows\.toml: (?!no flow file)"),
        ("x = 1\n", r"no \[flow\.f\]; there is none$"),
        ("flow = 3\n", r"no \[flow\.f\]; there is none$"),
        ("[flow.b]\n[flow.a]\n", r"no \[flow\.f\]; there is a, b$"),
        (
            "[flow.f]\nrun = 1\n" + STEP,
            r"\[flow\.f\] \['run'\]: a flow holds output, parallel, items and step$",
        ),
        ('[flow.f]\noutput = "a"\n', r"\[flow\.f\] holds no \[\[flow\.f\.step\]\] table$"),
        ("[flow.f]\nstep = []\n", r"holds no \[\[flow\.f\.step\]\] table$"),
        ("[flow.f]\nstep = [1]\n", r"holds no \[\[flow\.f\.step\]\] table$"),
        (STEP + 'model = "m"\n', r"step 1 \['model'\]: a step holds name, profile, say and each$"),
        ('[[flow.f.step]]\nname = "a"\nprofile = "p"\n', r"step 1: `say` is text, and required$"),
        (STEP.replace('"p"', '""'), r"step 1: `profile` is text, and required$"),
        (STEP + "each = 3\n", r"step 1: `each` names a variable or an earlier step's \.output$"),
        (STEP + 'each = ""\n', r"step 1: `each` names a variable"),
        (
            STEP.replace('"a"', '"1a"'),
            r"step 1: name '1a': a letter or _, then letters, digits and _$",
        ),
        (STEP + STEP, r"step 2: name 'a' is an earlier step's too$"),
        ('[flow.f]\noutput = "z"\n' + STEP, r"\[flow\.f\] output 'z' names no step$"),
        ("[flow.f]\nparallel = true\n" + STEP, r"parallel True: a whole number, 1 or more$"),
        ("[flow.f]\nparallel = 0\n" + STEP, r"parallel 0: a whole number, 1 or more$"),
        ('[flow.f]\nparallel = "2"\n' + STEP, r"parallel '2': a whole number, 1 or more$"),
        ("[flow.f]\nitems = 0\n" + STEP, r"\[flow\.f\] items 0: a whole number, 1 to 64$"),
        ("[flow.f]\nitems = 65\n" + STEP, r"\[flow\.f\] items 65: a whole number, 1 to 64$"),
        ("[flow.f]\nitems = true\n" + STEP, r"\[flow\.f\] items True: a whole number, 1 to 64$"),
    ],
)
def test_a_flow_file_that_cannot_be_read_whole_refuses_naming_what_is_wrong(tmp_path, text, said):
    if text is not None:
        (tmp_path / "flows.toml").write_text(text)
    with pytest.raises(FlowError, match=said):
        flow_from(tmp_path, "f")


def test_a_flow_file_that_is_not_a_file_refuses_with_the_systems_reason(tmp_path):
    (tmp_path / "flows.toml").mkdir()
    with pytest.raises(FlowError, match=r"flows\.toml: \[Errno \d+\]"):
        flow_from(tmp_path, "f")


def flow_of(*steps: Step) -> Flow:
    return Flow("f", steps, steps[-1].name)


def test_each_step_reads_the_earlier_steps_its_text_and_its_each_name_in_flow_order():
    flow = flow_of(
        Step("a", "p", "{topic} {{not a name}}"),
        Step("b", "p", "{a.text}"),
        Step("c", "p", "{item} of {b.output}", "a.output"),
        Step("d", "p", "{item}", "xs"),
    )
    assert read(flow, {"topic": "t", "xs": "[1, 2]"}) == [(), ("a",), ("a", "b"), ()]


@pytest.mark.parametrize(
    ("steps", "variables", "said"),
    [
        (
            (Step("a", "p", "one { two"),),
            {},
            r"step a: a lone '\{' in its text; write \{\{ or \}\} for one$",
        ),
        ((Step("a", "p", "one } two"),), {}, r"step a: a lone '\}' in its text"),
        ((Step("a", "p", "x"),), {"item": "v"}, r"the variable `item` is a fanout step's own item"),
        (
            (Step("a", "p", "{nope}"),),
            {},
            r"step a: \{nope\} names nothing: no variable given, no earlier step's \.text or \.output, "
            r"and only a fanout step has an item$",
        ),
        (
            (Step("a", "p", "{nope}", "xs"),),
            {"xs": "[]"},
            r"step a: \{nope\} names nothing: no variable given, no earlier step's \.text or \.output$",
        ),
        (
            (Step("a", "p", "{b.text}"), Step("b", "p", "x")),
            {},
            r"step a: \{b\.text\} names nothing",
        ),
        ((Step("a", "p", "x"), Step("b", "p", "{a.raw}")), {}, r"step b: \{a\.raw\} names nothing"),
        (
            (Step("a", "p", "{topic.text}"),),
            {"topic": "t"},
            r"step a: \{topic\.text\} names nothing",
        ),
        (
            (Step("a", "p", "x", "xs"),),
            {"xs": "not json"},
            r"each xs: the variable holds no JSON list$",
        ),
        (
            (Step("a", "p", "x", "xs"),),
            {"xs": '{"k": 1}'},
            r"each xs: the variable holds no JSON list$",
        ),
        ((Step("a", "p", "x", "zz"),), {}, r"step a: each zz names nothing: no variable given"),
        (
            (Step("a", "p", "x"), Step("b", "p", "x", "a.text")),
            {},
            r"step b: each a\.text names nothing",
        ),
        *(
            (
                (Step("a", "p", "x"), Step("b", "p", "x", f"a.output{path}")),
                {},
                rf"step b: each a\.output{re.escape(path)} names nothing",
            )
            for path in (".", ".x.y", ".x[0]", ".*", ".0", "[0]")
        ),
        (
            (Step("a", "p", "x", "xs"),),
            {"xs": json.dumps(list(range(65)))},
            r"step a: each xs has 65 items, over the flow's 64$",
        ),
    ],
)
def test_a_name_that_resolves_to_nothing_refuses_the_flow_naming_the_step(steps, variables, said):
    with pytest.raises(FlowError, match=said):
        read(flow_of(*steps), variables)


def test_a_template_fills_variables_texts_outputs_and_the_item():
    done = {"a": ("hello", {"k": 1}), "b": (["x", "y"], [1, 2])}
    text = "{v} | {a.text} | {a.output} | {b.text} | {b.output} | {item} | {{v}}"
    assert render(text, {"v": "V"}, done, item={"n": 1}) == (
        f"V | hello | {row_json({'k': 1})} | {row_json(['x', 'y'])} | {row_json([1, 2])} | "
        f"{row_json({'n': 1})} | {{v}}"
    )
    assert render("{item}", {}, {}, item="plain") == "plain"
    assert render("{item}", {"item": "given"}, {}, item="own") == "given"


def caster(store, *replies: str, fails: BaseException | None = None, interrupts=None):
    """Each step's actor on `store`, its backend the replies; `fails` raised as a step's box opens,
    `interrupts` a task cancelled as it opens, as a first SIGINT does."""

    @asynccontextmanager
    async def cast(profile):
        if fails is not None:
            raise fails
        if interrupts is not None:
            interrupts().cancel()
            await asyncio.sleep(0)
        yield Actor("flow-clerk", store=store), Profile(profile), scripted(*replies)

    return cast


def test_a_flow_names_each_run_as_it_opens_and_closes_with_its_output_steps_output():
    store, told = MemoryStore(), []
    flow = Flow("f", (Step("a", "w", "go"), Step("b", "w", "{item}", "xs")), "a", 1)
    ended = asyncio.run(
        run_flow(
            store, flow, {"xs": '["x", "y"]'}, caster(store, DONE), opened=lambda *t: told.append(t)
        )
    )
    assert (ended.outcome, ended.output, ended.failed) == ("success", {"result": "done"}, None)
    assert [w for w, _ in told] == ["flow f", "step a", "step b[0]", "step b[1]"]
    assert told[0][1] == ended.id and [s["run_id"] for s in asyncio.run(store.steps(ended.id))] == [
        i for _, i in told[1:]
    ]


def test_a_fanout_over_an_output_that_is_not_a_list_stops_the_flow_at_that_step():
    store = MemoryStore()
    flow = Flow("f", (Step("a", "w", "go"), Step("b", "w", "{item}", "a.output")), "b")
    ended = asyncio.run(run_flow(store, flow, {}, caster(store, DONE)))
    assert (ended.outcome, ended.failed) == ("stopped", "b")
    assert ended.output == {"failed": "b", "error": "each a.output is not a list"}
    assert [s["name"] for s in asyncio.run(store.steps(ended.id))] == ["a"]
    row = asyncio.run(store.result(ended.id))
    assert row["outcome"] == "stopped" and json.loads(row["output"]) == ended.output


def planned(reply: str, each: str, items: int = 64, parallel: int = 4):
    """A flow whose first step, `a`, replies `reply` and whose second, `b`, fans out over `each`: how it
    ended and the names of the runs it opened."""
    store = MemoryStore()

    @asynccontextmanager
    async def cast(profile):
        said = reply if profile == "planner" else DONE
        yield Actor("flow-clerk", store=store), Profile(profile), scripted(said)

    steps = (Step("a", "planner", "go"), Step("b", "w", "{item}", each))
    ended = asyncio.run(run_flow(store, Flow("f", steps, "b", parallel, items), {}, cast))
    return ended, [s["name"] for s in asyncio.run(store.steps(ended.id))]


def test_a_fanout_runs_once_per_item_of_a_list_a_step_wrote_in_a_field_of_its_output():
    ended, runs = planned('OUT{items: ["x", "y"]}', "a.output.items", parallel=1)
    assert ended.outcome == "success" and ended.output == [{"result": "done"}] * 2
    assert runs == ["a", "b[0]", "b[1]"]


@pytest.mark.parametrize(
    ("reply", "each"),
    [
        # the whole output is a table of fields, never a list, whatever a field of it holds
        ('OUT{items: ["x", "y"]}', "a.output"),
        ("OUT{output: [1, 2]}", "a.output"),
        ("<lvar v>[1, 2]</lvar>OUT{result: [v]}", "a.output"),
        ('OUT{items: ["x"]}', "a.output.rows"),
        ('OUT{items: "[1, 2]"}', "a.output.items"),  # text, whatever it spells
        ("<lvar v>[1, 2]</lvar>OUT{items: [v]}", "a.output.items"),
    ],
)
def test_an_each_that_names_no_list_in_a_steps_output_stops_the_flow(reply, each):
    ended, runs = planned(reply, each)
    assert (ended.outcome, ended.failed, runs) == ("stopped", "b", ["a"])
    assert ended.output == {"failed": "b", "error": f"each {each} is not a list"}


def test_a_field_of_a_fanouts_outputs_names_no_list():
    store = MemoryStore()
    steps = (Step("a", "w", "{item}", "xs"), Step("b", "w", "{item}", "a.output.result"))
    ended = asyncio.run(run_flow(store, Flow("f", steps, "b"), {"xs": "[1]"}, caster(store, DONE)))
    assert ended.output == {"failed": "b", "error": "each a.output.result is not a list"}


@pytest.mark.parametrize(("most", "n"), [(64, 64), (2, 2)])
def test_a_written_list_as_long_as_the_flow_allows_runs_whole(most, n):
    ended, runs = planned(f"OUT{{items: {list(range(n))}}}", "a.output.items", most)
    assert ended.outcome == "success" and len(ended.output) == n
    assert sorted(runs) == sorted(["a", *(f"b[{k}]" for k in range(n))])


@pytest.mark.parametrize(("most", "n"), [(64, 65), (2, 3)])
def test_a_written_list_over_what_the_flow_allows_stops_it_and_opens_none_of_its_runs(most, n):
    ended, runs = planned(f"OUT{{items: {list(range(n))}}}", "a.output.items", most)
    assert (ended.outcome, ended.failed, runs) == ("stopped", "b", ["a"])
    assert ended.output == {
        "failed": "b",
        "error": f"each a.output.items has {n} items, over the flow's {most}",
    }


def test_an_empty_list_runs_nothing_and_the_flow_goes_on():
    ended, runs = planned("OUT{items: []}", "a.output.items")
    assert (ended.outcome, ended.output, runs) == ("success", [], ["a"])


def test_a_flow_built_in_code_holds_the_same_ceiling():
    with pytest.raises(FlowError, match=r"^items 65: a whole number, 1 to 64$"):
        Flow("f", (Step("a", "p", "x"),), "a", items=65)


def test_a_step_whose_box_fails_stops_the_flow_and_no_later_step_opens():
    store = MemoryStore()
    flow = Flow("f", (Step("a", "w", "go"), Step("b", "w", "{a.text}")), "b")
    ended = asyncio.run(
        run_flow(store, flow, {}, caster(store, fails=RuntimeError("no such profile")))
    )
    assert (ended.outcome, ended.failed) == ("stopped", "a")
    assert ended.output == {
        "failed": "a",
        "outcome": "stopped",
        "error": "RuntimeError: no such profile",
    }
    assert asyncio.run(store.steps(ended.id)) == []


class Paced(MemoryStore):
    """A memory store whose flow `at` (open or close) cancels the flow's task `cancels` times as it
    starts, as interrupts landing there would, then writes its row, or is refused when `fails`. `torn`:
    the row opened, two interrupts land at once and the open's own task is cancelled first, as the loop's
    end does after a second SIGINT. `seen` is what it did, in order."""

    def __init__(self, at: str, cancels: int = 0, fails: bool = False, torn: bool = False):
        super().__init__()
        self.at, self.cancels, self.fails, self.torn = at, cancels, fails, torn
        self.task: asyncio.Task | None = None
        self.seen: list[str] = []

    async def _paced(self, what: str, write) -> None:
        self.seen.append(what)
        if what == self.at:
            try:
                for _ in range(self.cancels):
                    self.task.cancel()
                    for _ in range(3):
                        await asyncio.sleep(0)
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                self.seen.append("cut")
                raise
            if self.fails:
                raise RuntimeError(f"{what}: made-up refusal")
        await write()
        self.seen.append(f"{what} written")
        if what == self.at and self.torn:
            command = self.task
            asyncio.get_running_loop().call_soon(lambda: (command.cancel(), command.cancel()))
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

    async def open_flow(self, *args, **kwargs):
        await self._paced("open", lambda: super(Paced, self).open_flow(*args, **kwargs))

    async def close_flow(self, *args):
        await self._paced("close", lambda: super(Paced, self).close_flow(*args))


TWO_STEPS = Flow("f", (Step("a", "w", "go"), Step("b", "w", "{a.text}")), "b")


def drive(store: Paced, cast=None) -> tuple[object, list]:
    """The flow run as a command's own task; what it returned or raised, and the ids it was told."""
    told: list = []

    async def main():
        store.task = asyncio.ensure_future(
            run_flow(
                store,
                TWO_STEPS,
                {},
                cast or caster(store, DONE, DONE),
                opened=lambda *t: told.append(t),
            )
        )
        try:
            return await store.task
        except Exception as e:
            return e
        except asyncio.CancelledError as e:
            return e

    return asyncio.run(main()), told


def notes(e: BaseException) -> list[str]:
    return getattr(e, "__notes__", [])


def flow_id(note: str) -> str:
    return re.match(r"flow ([0-9a-f]{32}): ", note).group(1)


def test_the_first_interrupt_in_the_open_lets_it_finish_gives_its_id_and_closes_its_row_stopped():
    store = Paced("open", cancels=1)
    raised, told = drive(store)
    assert isinstance(raised, asyncio.CancelledError) and notes(raised) == []
    assert store.seen == ["open", "open written", "close", "close written"]  # no step opened
    ((what, fid),) = told
    assert what == "flow f" and asyncio.run(store.steps(fid)) == []
    row = asyncio.run(store.result(fid))
    assert row["outcome"] == "stopped" and json.loads(row["output"]) == {
        "failed": None,
        "error": "CancelledError",
    }


def test_a_second_interrupt_in_the_open_cuts_it_and_says_its_row_may_stay_open():
    store = Paced("open", cancels=2)
    raised, told = drive(store)
    assert isinstance(raised, asyncio.CancelledError) and told == []
    assert store.seen == ["open", "cut"]  # no close after it
    (said,) = notes(raised)
    assert re.fullmatch(r"flow [0-9a-f]{32}: its open was cut, so its row may stay open", said)
    with pytest.raises(StoreError):
        asyncio.run(store.result(flow_id(said)))


def test_an_open_whose_own_task_the_loops_end_cancelled_says_its_row_may_stay_open():
    # the store wrote the row, then the open's task was cancelled before the flow read its end: whether
    # the row is there is not known to the flow, so it says the row may stay open and closes nothing
    store = Paced("open", torn=True)
    raised, told = drive(store)
    assert isinstance(raised, asyncio.CancelledError) and told == []
    assert store.seen == ["open", "open written"]
    (said,) = notes(raised)
    assert said == f"flow {flow_id(said)}: its open was cut, so its row may stay open"
    assert asyncio.run(store.result(flow_id(said))).get("outcome") is None


def test_an_open_the_store_refuses_closes_nothing_and_goes_on_as_itself():
    store = Paced("open", fails=True)
    raised, told = drive(store)
    assert isinstance(raised, RuntimeError) and str(raised) == "open: made-up refusal"
    assert notes(raised) == [] and told == [] and store.seen == ["open"]


def test_an_open_refused_under_an_interrupt_is_named_and_the_interrupt_goes_on_in_its_place():
    store = Paced("open", cancels=1, fails=True)
    raised, told = drive(store)
    assert isinstance(raised, asyncio.CancelledError) and isinstance(raised.__cause__, RuntimeError)
    (said,) = notes(raised)
    assert re.fullmatch(
        r"flow [0-9a-f]{32}: its open failed \(RuntimeError: open: made-up refusal\); its row may stay open",
        said,
    )
    assert told == [] and store.seen == ["open"]


def test_the_first_interrupt_in_the_close_lets_it_finish_and_goes_on_after_it():
    store = Paced("close", cancels=1)
    raised, told = drive(store)
    assert isinstance(raised, asyncio.CancelledError) and notes(raised) == []
    assert store.seen == ["open", "open written", "close", "close written"]
    assert asyncio.run(store.result(told[0][1]))["outcome"] == "success"


def test_a_second_interrupt_in_the_close_cuts_it_and_says_its_row_may_stay_open():
    store = Paced("close", cancels=2)
    raised, told = drive(store)
    fid = told[0][1]
    assert isinstance(raised, asyncio.CancelledError)
    assert notes(raised) == [f"flow {fid}: its close was cut, so its row may stay open"]
    assert store.seen == ["open", "open written", "close", "cut"]
    assert asyncio.run(store.result(fid)).get("outcome") is None


def test_an_interrupt_in_a_step_closes_the_flow_stopped_at_that_step():
    store = Paced("none")
    raised, told = drive(store, caster(store, DONE, interrupts=lambda: store.task))
    assert isinstance(raised, asyncio.CancelledError) and notes(raised) == []
    fid = told[0][1]
    row = asyncio.run(store.result(fid))
    assert row["outcome"] == "stopped" and json.loads(row["output"]) == {
        "failed": "a",
        "error": "CancelledError",
    }


def test_a_close_the_store_refuses_goes_on_as_itself():
    store = Paced("close", fails=True)
    raised, _ = drive(store)
    assert (
        isinstance(raised, RuntimeError)
        and str(raised) == "close: made-up refusal"
        and notes(raised) == []
    )


def test_a_close_refused_after_an_interrupt_in_a_step_is_named_and_the_interrupt_goes_on():
    store = Paced("close", fails=True)
    raised, told = drive(store, caster(store, DONE, interrupts=lambda: store.task))
    fid = told[0][1]
    assert isinstance(raised, asyncio.CancelledError) and isinstance(raised.__cause__, RuntimeError)
    assert notes(raised) == [
        f"flow {fid}: its close failed (RuntimeError: close: made-up refusal); its row may stay open"
    ]
    assert asyncio.run(store.result(fid)).get("outcome") is None


def test_a_cancel_after_a_keyboard_interrupt_cuts_the_close_and_the_keyboard_interrupt_goes_on():
    # a cancel that comes after a KeyboardInterrupt is the second SIGINT's: the close is cut, and what
    # goes on is the KeyboardInterrupt, not the cancel that came late
    store = Paced("close", cancels=1)
    with pytest.raises(KeyboardInterrupt) as raised:
        drive(store, caster(store, fails=KeyboardInterrupt()))
    (said,) = notes(raised.value)
    assert re.fullmatch(r"flow [0-9a-f]{32}: its close was cut, so its row may stay open", said)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert store.seen == ["open", "open written", "close", "cut"]
