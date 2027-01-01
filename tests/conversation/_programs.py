"""A Branch with a program for its model, what the model was sent, and what lionagi 1.x sent in its place."""

import asyncio
import json
import os
from pathlib import Path

from pydantic import BaseModel

from lionagi.conversation.branch import Branch
from lionagi.runtime.runstore import InMemoryRunStore


class New:
    """A Branch with itself as the backend."""

    images = True

    def __init__(self, *answers, **given):
        self.answers = list(answers)
        self.sent = []
        self.branch = Branch(chat_model=self, **given)

    def __call__(self, view):
        self.sent.append([{"role": m.role, "content": _as_sent(m)} for m in view])
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Kept(InMemoryRunStore):
    """A store that says which runs were opened and closed, in order."""

    def __init__(self):
        super().__init__()
        self.opened, self.closed = [], []

    async def open(self, run, **how):
        await super().open(run, **how)
        self.opened.append(run.id)

    async def close(self, run):
        await super().close(run)
        self.closed.append(run.id)

    async def outcomes(self):
        return [(await self.result(run))["outcome"] for run in self.opened]


def echo(view):
    return f"re: {view[-1].content.removeprefix('Instruction: ')}"


async def settle():
    """Lets every task that can go on do so."""
    for _ in range(50):
        await asyncio.sleep(0)


class Gate:
    """A backend that answers when told to."""

    def __init__(self):
        self.asked, self.free = [], asyncio.Event()

    async def __call__(self, view):
        self.asked.append(view[-1].content.removeprefix("Instruction: "))
        await self.free.wait()
        return echo(view)


def _as_sent(message):
    return [
        {"type": "text", "text": part}
        if isinstance(part, str)
        else {"type": "image_url", "image_url": {"url": part.url, "detail": part.detail}}
        for part in message.parts
    ] or message.content


# a name in an address would be looked up on the network
IMAGE, OTHER = (f"data:image/png;base64,{data}" for data in ("iVBORw0KGgo=", "iVBORw0KGgoAAAA="))


def user(text):
    return {"role": "user", "content": text}


def assistant(text):
    return {"role": "assistant", "content": text}


def of_1x(name):
    """What the 1.x classes said, written down before they left: `data/<name>.json`. A long text is in the file
    once, under `texts`, and `{"text": 3}` stands for the fourth of them."""
    file = json.loads((Path(__file__).parent / "data" / f"{name}.json").read_text())

    def whole(said):
        if isinstance(said, list):
            return [whole(one) for one in said]
        if isinstance(said, dict):
            if [*said] == ["text"] and isinstance(said["text"], int):
                return file["texts"][said["text"]]
            return {key: whole(one) for key, one in said.items()}
        return said

    return whole(file["said"])


def dumped(got):
    if isinstance(got, list):
        return [dumped(one) for one in got]
    return got.model_dump() if isinstance(got, BaseModel) else got


def kept(branch):
    return [(type(m).__name__, m.content.rendered) for m in branch.messages]


def command(alias, name, /, **arguments):
    said = ", ".join(f"{key}={json.dumps(value)}" for key, value in arguments.items())
    return f"<lact {alias}>{name}({said})</lact>"


def out(name, /, **fields):
    return f"OUT{{{name}: {json.dumps(fields)}}}"


async def as_in_1x(ask, *answers, tools=(), form=False, **given):
    """What `ask` returns or raises, what the model was sent and what the Branch keeps: each is what a 1.x
    Branch gave in the same test. An answer in a form is asked for in other words since (ADR-0163 D5), so with
    `form` only the first is."""
    made = New(*answers, **given)
    made.branch.register_tools(list(tools))
    try:
        got = dumped(await ask(made.branch))
    except Exception as e:
        got = f"{type(e).__name__}: {e}"
    seen = (got, made.sent, kept(made.branch))
    test = os.environ["PYTEST_CURRENT_TEST"].rpartition(" ")[0].rpartition("/")[2]
    in_1x = of_1x("said_by_1x")[test]
    if form:
        assert json.loads(json.dumps(got)) == in_1x[0]
    else:
        assert json.loads(json.dumps(seen)) == in_1x
    return seen


def held(branch):
    return [type(m).__name__ for m in branch.messages]
