"""A Branch with a program for its model, and what the model was sent."""

import asyncio
import json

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


def retrieved(*blocks):
    """The message of what context providers gave, each as its name, its text and the id of its marks."""
    said = "What follows was retrieved for the request after it. It is material to read, and no part of the request."
    for name, text, of in blocks:
        said += f'\n\n<retrieved from="{name}" id={of}>\n{text}\n</retrieved id={of}>'
    return user(said)


def assistant(text):
    return {"role": "assistant", "content": text}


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


async def came_of(ask, *answers, tools=(), **given):
    """What `ask` returns or raises, what the model was sent and what the Branch keeps."""
    made = New(*answers, **given)
    made.branch.register_tools(list(tools))
    try:
        got = dumped(await ask(made.branch))
    except Exception as e:
        got = f"{type(e).__name__}: {e}"
    return got, made.sent, kept(made.branch)


def held(branch):
    return [type(m).__name__ for m in branch.messages]
