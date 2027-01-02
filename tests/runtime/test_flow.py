"""The flow driver (ADR-0156 D5): a flow file read whole, every name its templates read checked before
any row is written, its steps run in order and a fanout's items together, the first step that does not
succeed stopping it, and an interrupt in the flow's open or close carried or cut as the store allows."""

import asyncio
import json
import re
from contextlib import asynccontextmanager

import pytest

from lionagi.runtime import Actor, InMemoryRunStore, Profile, StoreError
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
        ("[flow.f]\nitems = 0\n" + STEP, r"\[flow\.f\] items 0: a whole number, 1 or more$"),
        ("[flow.f]\nitems = true\n" + STEP, r"\[flow\.f\] items True: a whole number, 1 or more$"),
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
        Step("c", "p", "{item} of {b.output}", "a.output.xs"),
        Step("d", "p", "{item}", "xs"),
        Step("e", "p", "{item}", "d.output"),
    )
    assert read(flow, {"topic": "t", "xs": "[1, 2]"}) == [(), ("a",), ("a", "b"), (), ("d",)]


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
            (Step("a", "p", "x"), Step("b", "p", "x", "a.output")),
            {},
            r"step b: each a\.output is never a list: the output of a step without `each` is a table of "
            r"fields; name the one that holds the list, a\.output\.<field>$",
        ),
        (
            (Step("a", "p", "x", "xs"), Step("b", "p", "x", "a.output.result")),
            {"xs": "[1]"},
            r"step b: each a\.output\.result is never a list: a fanout's output is the list of its runs' "
            r"outputs and has no fields; name it whole, a\.output$",
        ),
    ],
)
def test_a_name_that_resolves_to_nothing_refuses_the_flow_naming_the_step(steps, variables, said):
    with pytest.raises(FlowError, match=said):
        read(flow_of(*steps), variables)


def test_a_given_list_is_held_to_what_the_flow_names_and_to_nothing_else():
    step, xs = Step("a", "p", "{item}", "xs"), {"xs": json.dumps(list(range(300)))}
    assert read(flow_of(step), xs) == [()]
    with pytest.raises(FlowError, match=r"step a: each xs has 300 items, over the flow's 299$"):
        read(Flow("f", (step,), "a", items=299), xs)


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
    store, told = InMemoryRunStore(), []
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


def planned(
    replies: str | tuple[str, ...],
    *each: str,
    items: int | None = None,
    parallel: int = 4,
    store=None,
):
    """A flow whose first step, `a`, gives `replies` in turn, one reply at every turn when it is one, and
    whose later steps, `b` and on, each fan out over one of `each`: how it ended, the names of the runs it
    opened, and what `a`'s model was shown, by turn."""
    store = store or InMemoryRunStore()
    shown: list[str] = []
    turns = iter(replies if isinstance(replies, tuple) else (replies,) * 9)

    async def planner(messages) -> str:
        shown.append(str(messages[-1].content))
        return next(turns)

    @asynccontextmanager
    async def cast(profile):
        backend = planner if profile == "planner" else scripted(DONE)
        yield Actor("flow-clerk", store=store), Profile(profile), backend

    fanouts = [Step(n, "w", "{item}", e) for n, e in zip("bcd", each, strict=False)]
    flow = Flow("f", (Step("a", "planner", "go"), *fanouts), "b", parallel, items)
    ended = asyncio.run(run_flow(store, flow, {}, cast))
    return ended, [s["name"] for s in asyncio.run(store.steps(ended.id))], shown


def test_a_fanout_runs_once_per_item_of_a_list_a_step_wrote_in_a_field_of_its_output():
    ended, runs, _ = planned('OUT{items: ["x", "y"]}', "a.output.items", parallel=1)
    assert ended.outcome == "success" and ended.output == [{"result": "done"}] * 2
    assert runs == ["a", "b[0]", "b[1]"]


NOT_A_LIST = (
    "items is not a list, and a later step runs once for each item of it. Write it as a list: "
    'OUT{items: ["a", "b"]}, or OUT{items: ["a"]} for one item'
)
MISSING = NOT_A_LIST.replace("is not a list", "is missing", 1)
NO_LISTS = [
    ('OUT{rows: ["x"]}', MISSING),
    ('OUT{items: "[1, 2]"}', NOT_A_LIST),  # text, whatever it spells
    ("<lvar v>x</lvar>OUT{items: [v]}", NOT_A_LIST),  # one alias hands on its value
    ("<lvar v>[1, 2]</lvar>OUT{items: [v]}", NOT_A_LIST),  # and the text of a list is text
]


@pytest.mark.parametrize(("reply", "why"), NO_LISTS)
def test_a_step_whose_field_a_fanout_reads_is_told_it_is_no_list_and_writes_it_again(reply, why):
    ended, runs, shown = planned((reply, 'OUT{items: ["x"]}'), "a.output.items")
    assert (ended.outcome, ended.output, runs) == ("success", [{"result": "done"}], ["a", "b[0]"])
    assert len(shown) == 2 and why not in shown[0] and f"OUT{{}} refused: {why}" in shown[1]


@pytest.mark.parametrize(("reply", "why"), NO_LISTS)
def test_a_step_that_never_writes_the_list_ends_refused_and_the_flow_stops_there(reply, why):
    store = InMemoryRunStore()
    ended, runs, shown = planned(reply, "a.output.items", store=store)
    assert (ended.outcome, ended.failed, runs, len(shown)) == ("stopped", "a", ["a"], 3)
    assert ended.output == {"failed": "a", "outcome": "refused", "error": why}
    row = asyncio.run(store.result(ended.id))
    assert row["outcome"] == "stopped" and json.loads(row["output"]) == ended.output


def test_every_field_a_later_step_reads_is_held_to_a_list_and_no_other_is():
    one = 'OUT{items: ["x"], rows: "r", note: "n"}'
    both = 'OUT{items: ["x"], rows: ["r"], note: "n"}'
    ended, runs, shown = planned((one, both), "a.output.items", "a.output.rows")
    assert (ended.outcome, runs) == ("success", ["a", "b[0]", "c[0]"])
    assert "OUT{} refused: rows is not a list" in shown[1]


def test_a_step_no_fanout_reads_a_field_of_is_held_to_no_list():
    store = InMemoryRunStore()

    @asynccontextmanager
    async def cast(profile):
        said = 'OUT{items: ["x"]}' if profile == "planner" else DONE
        yield Actor("flow-clerk", store=store), Profile(profile), scripted(said)

    flow = flow_of(
        Step("a", "planner", "go"),
        Step("b", "w", "{a.text}"),
        Step("c", "w", "{item}", "a.output.items"),
    )
    ended = asyncio.run(run_flow(store, flow, {}, cast))
    assert (ended.outcome, ended.output) == ("success", [{"result": "done"}])


@pytest.mark.parametrize(("most", "n"), [(None, 100), (2, 2)])
def test_a_written_list_as_long_as_the_flow_allows_runs_whole(most, n):
    ended, runs, _ = planned(f"OUT{{items: {list(range(n))}}}", "a.output.items", items=most)
    assert ended.outcome == "success" and len(ended.output) == n
    assert sorted(runs) == sorted(["a", *(f"b[{k}]" for k in range(n))])


def test_a_written_list_over_what_the_flow_allows_is_refused_and_never_cut():
    most, n = 2, 3
    long, fits = (f"OUT{{items: {list(range(k))}}}" for k in (n, most))
    why = f"items has {n} items, over the flow's {most}, and a later step runs once for each"
    ended, runs, _ = planned(long, "a.output.items", items=most)
    assert (ended.outcome, ended.failed, runs) == ("stopped", "a", ["a"])
    assert ended.output == {"failed": "a", "outcome": "refused", "error": why}
    ended, _, shown = planned((long, fits), "a.output.items", items=most)
    assert ended.outcome == "success" and len(ended.output) == most
    assert f"OUT{{}} refused: {why}" in shown[1]


def test_an_empty_list_runs_nothing_and_the_flow_goes_on():
    ended, runs, _ = planned("OUT{items: []}", "a.output.items")
    assert (ended.outcome, ended.output, runs) == ("success", [], ["a"])


@pytest.mark.parametrize(
    ("wrong", "said"),
    [
        ({"items": 0}, "items 0: a whole number, 1 or more"),
        ({"parallel": 0}, "parallel 0: a whole number, 1 or more"),
        ({"output": "b"}, "output 'b' names no step"),
    ],
)
def test_a_flow_built_in_code_is_refused_for_what_a_file_is(wrong, said):
    with pytest.raises(FlowError, match=f"^{said}$"):
        Flow(**{"name": "f", "steps": (Step("a", "p", "x"),), "output": "a"} | wrong)


def test_the_items_of_a_fanout_on_one_actor_are_told_each_as_its_own_run():
    store, told = InMemoryRunStore(), []
    actor = Actor("flow-clerk", store=store)

    @asynccontextmanager
    async def cast(profile):
        yield actor, Profile(profile), scripted(DONE)

    flow = Flow("f", (Step("a", "w", "{item}", "xs"),), "a")
    ended = asyncio.run(
        run_flow(store, flow, {"xs": "[1, 2, 3]"}, cast, opened=lambda *t: told.append(t))
    )
    rows = asyncio.run(store.steps(ended.id))
    assert sorted(told[1:]) == sorted((f"step {s['name']}", s["run_id"]) for s in rows)


def test_a_step_whose_box_fails_stops_the_flow_and_no_later_step_opens():
    store = InMemoryRunStore()
    flow = Flow("f", (Step("a", "w", "go"), Step("b", "w", "{a.text}")), "b")
    ended = asyncio.run(
        run_flow(store, flow, {}, caster(store, fails=RuntimeError("no such profile")))
    )
    assert (ended.outcome, ended.failed) == ("stopped", "a")
    assert ended.output == {
        "failed": "a",
        "outcome": "failed",
        "error": "RuntimeError: no such profile",
    }
    assert asyncio.run(store.steps(ended.id)) == []


def test_a_step_whose_run_an_error_ends_is_in_the_flows_output_as_its_row_has_it():
    store = InMemoryRunStore()

    @asynccontextmanager
    async def cast(profile):
        def backend(messages):
            raise TimeoutError("no answer in time")

        yield Actor("flow-clerk", store=store), Profile(profile), backend

    ended = asyncio.run(run_flow(store, TWO_STEPS, {}, cast))
    # the flow stopped itself at the step, and names no error of its own
    row = asyncio.run(store.result(ended.id))
    assert (ended.outcome, row["outcome"], row["error"]) == ("stopped", "stopped", None)
    (step,) = asyncio.run(store.steps(ended.id))
    assert (ended.output["outcome"], step["outcome"]) == ("timed_out", "timed_out")
    assert ended.output["error"] == "TimeoutError: no answer in time"
    assert asyncio.run(store.result(step["run_id"]))["error"] == ended.output["error"]


class Paced(InMemoryRunStore):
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

    async def close_flow(self, *args, **kwargs):
        await self._paced("close", lambda: super(Paced, self).close_flow(*args, **kwargs))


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


def test_the_first_interrupt_in_the_open_lets_it_finish_gives_its_id_and_closes_its_row_cancelled():
    store = Paced("open", cancels=1)
    raised, told = drive(store)
    assert isinstance(raised, asyncio.CancelledError) and notes(raised) == []
    assert store.seen == ["open", "open written", "close", "close written"]  # no step opened
    ((what, fid),) = told
    assert what == "flow f" and asyncio.run(store.steps(fid)) == []
    row = asyncio.run(store.result(fid))
    assert (row["outcome"], row["error"]) == ("cancelled", "CancelledError")
    assert json.loads(row["output"]) == {"failed": None, "error": "CancelledError"}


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


def test_an_interrupt_in_a_step_closes_the_flow_cancelled_at_that_step():
    store = Paced("none")
    raised, told = drive(store, caster(store, DONE, interrupts=lambda: store.task))
    assert isinstance(raised, asyncio.CancelledError) and notes(raised) == []
    fid = told[0][1]
    row = asyncio.run(store.result(fid))
    assert (row["outcome"], row["error"]) == ("cancelled", "CancelledError")
    assert json.loads(row["output"]) == {"failed": "a", "error": "CancelledError"}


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
