"""The comparison of `benchmarks/operate_answers.py`: that its tasks take the right answer and no other, and what it
judges."""

import json

import pytest

from benchmarks import operate_answers as compared
from lionagi.backends import openrouter
from tests.conversation.test_run import Served

TASKS = [*compared.TASKS]


def replies(asked, **changed):
    """What a model with the right answer writes, with some of its fields `changed`."""
    calls = [
        f"<lact a{n}>{tool.__name__}({json.dumps(given)})</lact>"
        for n, (tool, given) in enumerate(asked.calls)
    ]
    for n, (tool, given) in enumerate(asked.calls):
        name = next(iter(tool.__annotations__))
        calls[n] = f"<lact a{n}>{tool.__name__}({name}={json.dumps(given)})</lact>"
    said = ["\n".join(calls)] if calls else []
    if asked.form is not None:
        reason = {"reason": {"title": "why", "content": "because"}} if asked.reason else {}
        said.append(json.dumps({**asked.right, **reason, **changed}))
    return said


async def is_right(asked, said):
    said = iter(said)
    return compared.is_right((await compared.answered(lambda view: next(said), asked))[0], asked)


@pytest.mark.parametrize("task", TASKS)
async def test_the_right_answer_is_right_whatever_the_data(task):
    for n in range(40):
        asked = compared.TASKS[task](n)
        assert await is_right(asked, replies(asked)), n


@pytest.mark.parametrize(
    "task, changed",
    [
        ("flat", {"city": "Rome"}),
        ("nested", {"customer": {"name": "x", "address": {"street": "y", "city": "z"}}}),
        ("list", {"items": []}),
        ("bounds", {"share": 0.0}),
        ("reason", {"total": 0}),
        ("two tools", {"country": "Italy"}),
        ("needs a result", {"total": 0}),
    ],
)
async def test_another_answer_is_wrong(task, changed):
    asked = compared.TASKS[task](1)
    assert not await is_right(asked, replies(asked, **changed))


async def test_a_country_is_right_under_its_other_name():
    asked = compared.TASKS["two tools"](1)
    assert asked.right["country"] == "Czechia"
    assert await is_right(asked, replies(asked, country="Czech Republic"))


@pytest.mark.parametrize("task", ["two tools", "needs a result"])
async def test_an_answer_without_its_calls_is_wrong(task):
    asked = compared.TASKS[task](1)
    assert not await is_right(asked, replies(asked)[1:])


async def test_a_line_says_what_an_answer_took(monkeypatch):
    asked = compared.TASKS["needs a result"](0)
    said = replies(asked)
    served = Served(*({"content": text} for text in (said[0], "I think so.", said[1])))
    monkeypatch.setattr(openrouter._transport, "_open", served)
    monkeypatch.setenv("OPENAI_API_KEY", "a.made.up.key")
    row = await compared._row("openai/m", "needs a result", 0)
    assert (row["right"], row["requests"], row["repaired"]) == (True, 3, 1)
    assert row["said"] == [said[0], "I think so.", said[1]]
    json.dumps(row)


def rows(wrong=(), model="a", times=10):
    figures = dict.fromkeys(compared.FIGURES, 1)
    return [
        {"model": model, "task": task, "n": n, **figures, "right": (task, n) not in wrong}
        for task in TASKS
        for n in range(times)
    ]


FIVE = [("flat", n) for n in range(5)]
NEEDS = ("needs a result", 0)


@pytest.mark.parametrize(
    "old, new, holds",
    [
        (rows(), rows(), True),
        (rows(), rows([NEEDS]), False),
        (rows([NEEDS]), rows([("flat", 0)]), True),
        (rows([("flat", 0)]), rows([NEEDS]), False),  # as many in all, and not where it counts
        (rows() + rows(FIVE, "b"), rows(FIVE[1:]) + rows(model="b"), True),
        (rows() + rows(FIVE, "b"), rows(FIVE) + rows(model="b"), False),  # one model has five fewer
        (rows(), rows(times=9), False),
        ([], [], False),
    ],
)
def test_all_the_bars_have_to_hold(old, new, holds):
    lines, judged = compared.judged(old, new)
    assert judged is holds, "\n".join(lines)


def test_an_answer_that_never_came_is_not_judged():
    came = rows()
    came[3] = {"model": "a", "task": "flat", "n": 3, "error": "TimeoutError: "}
    lines, holds = compared.judged(rows(), came)
    assert not holds and "1 answers are on one side only" in lines[0]
