"""A dict as `response_format`, with more asked for beside its keys."""

import pytest
from pydantic import BaseModel

from lionagi.testing import TestBranch

KEYS = {"verdict": "the verdict", "the score": "from 1 to 5", "copy": None}
SAID = '{"verdict": "good", "the score": 3, "copy": "c"'
HAS = {"verdict": "good", "the score": 3, "copy": "c"}


class Mood(BaseModel):
    mood: str


def add(a: int, b: int) -> int:
    return a + b


def answering(*texts):
    return TestBranch.from_responses([{"type": "text", "content": text} for text in texts])


async def test_the_keys_stay_when_a_reason_or_a_field_is_asked_for_beside_them():
    branch = answering(SAID + ', "reason": {"title": "t", "content": "c"}, "mood": "calm"}')
    got = await branch.operate(
        instruction="go", response_format=KEYS, reason=True, field_models=[Mood]
    )
    reason = got.pop("reason")
    assert got == {**HAS, "mood": "calm"} and reason.content == "c"
    (call,) = TestBranch.calls(branch)
    assert "from 1 to 5" in str(call.payload)


async def test_the_keys_stay_when_the_model_may_call_tools():
    branch = answering("<lact c1>add(a=1, b=2)</lact>", SAID + "}")
    got = await branch.operate(instruction="go", response_format=KEYS, tools=[add], actions=True)
    assert {key: got[key] for key in KEYS} == HAS
    (result,) = got["action_responses"]
    assert result.output == 3 and got["action_required"] is True


async def test_a_key_with_the_name_of_what_is_asked_for_beside_it_is_the_programs_own():
    branch = answering('{"reason": "because", "verdict": "good"}')
    got = await branch.operate(
        instruction="go", response_format={"verdict": None, "reason": None}, reason=True
    )
    assert got == {"verdict": "good", "reason": "because"}


async def test_the_keys_are_shown_when_the_program_reads_the_text_itself():
    branch = answering("any")
    asked = {"instruction": "go", "response_format": KEYS, "skip_validation": True}
    assert await branch.operate(**asked, reason=True) == "any"
    assert "from 1 to 5" in str(TestBranch.calls(branch)[0].payload)


@pytest.mark.parametrize(
    "key", ["schema", "json", "model_x", "_x", "__base__", "field_1", "class", "a b", "1", "é"]
)
async def test_any_text_may_be_a_key(key, recwarn):
    import json

    branch = answering(json.dumps({key: 1, "other key": 2}))
    got = await branch.operate(instruction="go", response_format={key: "n", "other key": "m"})
    assert got == {key: 1, "other key": 2} and not recwarn.list
