"""The actor's edges a host meets: a store that refuses the run's open leaves no run behind, a store
that fails at the close of a run whose backend raised does not hide what ended it, a reply the backend
refused runs nothing and the model is told why, and a backend keeping a session says what it will do
with each view, which the notification passes on."""

import asyncio

import pytest

from lionagi.runtime import Actor, InMemoryRunStore, Kind, Profile, Reply, RunRequest, Success
from lionagi.runtime.actor import SessionPlan
from tests.runtime.test_actor import scripted

__all__ = ()

DONE = 'OUT{result: "done"}'


class Refusing(InMemoryRunStore):
    """A memory store that refuses a run's `open` or its `close`."""

    def __init__(self, at: str):
        super().__init__()
        self.at = at

    async def open(self, *args, **kwargs):
        if self.at == "open":
            raise RuntimeError("open refused")
        await super().open(*args, **kwargs)

    async def close(self, *args, **kwargs):
        if self.at == "close":
            raise RuntimeError("close refused")
        await super().close(*args, **kwargs)


def test_a_run_whose_open_the_store_refuses_raises_that_and_leaves_no_run_behind():
    actor = Actor("a", store=Refusing("open"))
    with pytest.raises(RuntimeError, match="open refused"):
        asyncio.run(actor.run(Profile("p"), RunRequest(inputs=("go",)), scripted(DONE)))
    assert actor.runs == {}


def test_a_close_that_fails_after_the_backend_raised_does_not_hide_the_backends_error():
    async def backend(messages):
        raise ValueError("provider down")

    actor = Actor("a", store=Refusing("close"))
    with pytest.raises(ValueError, match="provider down"):
        asyncio.run(actor.run(Profile("p"), RunRequest(inputs=("go",)), backend))
    assert actor.runs == {}


def test_a_reply_the_backend_refused_runs_nothing_and_the_model_is_told_why():
    replies = iter(
        [Reply('OUT{result: "early"}', refused="a mixed response: text beside a tool call"), DONE]
    )

    async def backend(messages):
        return next(replies)

    run = asyncio.run(
        Actor("a").run(Profile("p"), RunRequest(inputs=("go",), max_turns=3), backend)
    )
    assert isinstance(run.outcome, Success) and run.output == {"result": "done"} and run.turn == 2
    told = "\n".join(str(e.content) for e in run.record if e.kind is Kind.SYSTEM)
    assert "a mixed response: text beside a tool call" in told


class Session:
    """A backend keeping a session: each view's plan from `plans`, in order, and the replies."""

    def __init__(self, plans, replies):
        self.plans, self.replies = list(plans), iter(replies)
        self.forced: list[bool] = []

    def plan(self, view, *, forced, run):
        assert view and all(m.run == run for m in view)
        self.forced.append(forced)
        return self.plans.pop(0) if len(self.plans) > 1 else self.plans[0]  # the last one holds

    async def __call__(self, messages):
        return next(self.replies)


def notices(run) -> list[str]:
    return [
        str(e.content)
        for e in run.record
        if e.kind is Kind.SYSTEM and str(e.content).startswith("<system ")
    ]


def test_the_notification_says_what_a_session_keeping_backend_will_do_with_the_view():
    session = Session(
        [
            SessionPlan(restart=False, frees=120, tokens=999),
            SessionPlan(
                restart=False, frees=120, tokens=None
            ),  # told once: not again while it holds
            SessionPlan(restart=True, frees=50, tokens=None),
        ],
        ["thinking", "still thinking", DONE],
    )
    run = asyncio.run(
        Actor("a").run(Profile("p"), RunRequest(inputs=("go",), max_turns=3), session)
    )
    assert isinstance(run.outcome, Success) and session.forced == [False] * 3
    first, second, third = (
        next(n for n in notices(run) if n.startswith(f"<system turn={k}/")) for k in (1, 2, 3)
    )
    assert "session: still holds ~120 tokens of what you hid or summarized" in first
    assert "context: ~999 / " in first
    assert "session:" not in second
    assert (
        "session: starts over from this view; ~50 tokens it held beyond the view are gone" in third
    )


def test_a_fold_forced_by_the_views_budget_is_handed_to_the_session_as_forced():
    session = Session([SessionPlan(restart=True, frees=0, tokens=None)], [DONE, DONE, DONE])
    run = asyncio.run(
        Actor("a").run(
            Profile("p"), RunRequest(inputs=("go",), view_budget=1, max_turns=3), session
        )
    )
    assert session.forced and session.forced[0] is True
    first = notices(run)[0]
    assert (
        "folded: the view was ~" in first
        and "session: starts over from this view\n" in first + "\n"
    )
    assert "are gone" not in first
