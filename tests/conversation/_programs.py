"""One program over a 1.x Branch and over the new one: each has a `branch` and what it `sent`."""

from lionagi.conversation.branch import Branch
from lionagi.testing import TestBranch


class Old:
    """A 1.x Branch over a scripted endpoint. An answer that is an exception fails its call."""

    def __init__(self, *answers, **given):
        script = [
            {"type": "error", "message": str(a)}
            if isinstance(a, Exception)
            else {"type": "text", "content": a}
            for a in answers
        ]
        self.branch = TestBranch.from_responses(script, **{"name": None, "user": None, **given})

    @property
    def sent(self):
        return [call.payload["messages"] for call in TestBranch.calls(self.branch)]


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


def held(branch):
    return [type(m).__name__ for m in branch.messages]
