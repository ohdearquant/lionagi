# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What a chat given an `Instruction` sends: what the instruction holds, and what the call says over it."""

from pydantic import BaseModel

from lionagi.protocols.messages.instruction import InstructionContent

PICTURE, OTHER = (f"data:image/png;base64,{d}" for d in ("iVBORw0KGgo=", "iVBORw0KGgoAAAA="))


async def _sent(held: dict, **call) -> tuple[InstructionContent, list | str]:
    """What a chat given an `Instruction` sends for it: its content, and its message in the request."""
    from lionagi.protocols.messages import Instruction
    from lionagi.testing import TestBranch

    branch = TestBranch.from_responses([{"type": "text", "content": "ok"}])
    given = Instruction(content=InstructionContent(instruction="look", **held))
    ins, _ = await branch.chat(given, return_ins_res_message=True, **call)
    (asked,) = TestBranch.calls(branch)
    return ins.content, asked.payload["messages"][-1]["content"]


async def test_a_given_instruction_is_sent_with_everything_it_holds():
    """The call's own defaults are not values the caller gave, and take nothing out of it."""
    held = {
        "guidance": "be exact",
        "prompt_context": ["seen before"],
        "images": [PICTURE],
        "image_detail": "high",
    }
    content, (text, image) = await _sent(held)
    assert {name: getattr(content, name) for name in held} == held
    assert "be exact" in text["text"] and "seen before" in text["text"]
    assert image["image_url"] == {"url": PICTURE, "detail": "high"}


async def test_what_a_call_adds_leaves_the_form_it_asks_for():
    class Seen(BaseModel):
        cats: int

    content, text = await _sent({"response_format": Seen}, context=["at home"])
    assert content.response_format is Seen
    assert "at home" in text and "SeenRequest" in text


async def test_what_a_call_says_goes_over_what_a_given_instruction_holds():
    held = {"guidance": "be exact", "images": [PICTURE], "image_detail": "high"}
    content, _ = await _sent(held, guidance="be brief", images=[OTHER], image_detail="auto")
    assert content.guidance == "be brief"
    assert (content.images[-1], content.image_detail) == (OTHER, "auto")
