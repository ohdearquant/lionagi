"""A chat on a command-line agent: each call is handed the whole conversation, so the Branch alone holds
it and an edit of a message is what the next call reads."""

import pytest

from lionagi.backends import claude_code
from lionagi.backends.codex import Codex
from lionagi.conversation import Branch, iModel

__all__ = ()

TOLD = "<lact a>read(path='x')</lact>"  # what a run with commands would act on


@pytest.fixture
def claude(monkeypatch):
    """The program's answers; what each call was started with is in `sent`."""
    sent = []

    async def version(cli, env):
        return 0, "9.9.9 (Claude Code)"

    async def ran(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        call = {"args": args, "prompt": prompt, "model": model, "persist": persist}
        sent.append({**call, "system": system})
        return f"{TOLD} {len(sent)}", {
            "usage": {"input_tokens": 9, "output_tokens": 4},
            "total_cost_usd": 0.25,
        }

    monkeypatch.setattr(claude_code, "MEASURED", ("9.9.9",))
    monkeypatch.setattr(claude_code, "_version", version)
    monkeypatch.setattr(claude_code, "_identity", lambda cli: (cli, ()))
    monkeypatch.setattr(claude_code, "_exec", ran)
    return sent


@pytest.fixture
def codex(monkeypatch):
    sent = []

    async def catalog(self):
        return '{"models": []}'

    async def none(self, *args):
        return None

    async def ran(self, prompt, scratch):
        sent.append({"prompt": prompt.decode(), "model": self.model})
        usage = {"input_tokens": 9, "cached_input_tokens": 0, "output_tokens": 4}
        return f"{TOLD} {len(sent)}", usage, None, [], usage, None

    monkeypatch.setattr(Codex, "_catalog", catalog)
    monkeypatch.setattr(Codex, "_others", none)
    monkeypatch.setattr(Codex, "_attempt", ran)
    return sent


def transcript(*turns):
    said = [f"<{role}>\n{text}\n</{role}>" for role, text in turns]
    return "\n\n".join([*said, "<ASSISTANT>"])


@pytest.mark.asyncio
async def test_each_call_of_claude_code_is_the_conversation_as_it_stands(claude):
    b = Branch(system="Be brief.", chat_model=iModel(model="claude_code/haiku", cli="/a"))
    assert await b.chat_and_record("one") == f"{TOLD} 1"
    assert await b.chat_and_record("two") == f"{TOLD} 2"
    first, second = claude
    asked = f"Guidance: Be brief.\n{b.messages[1].rendered}"
    assert first["prompt"] == transcript(("USER", asked))
    assert second["prompt"] == transcript(
        ("USER", asked), ("ASSISTANT", f"{TOLD} 1"), ("USER", b.messages[3].rendered)
    )
    for call in claude:  # no session is kept, and none is gone back to
        assert call["persist"] is False and "--resume" not in call["args"]
        assert call["model"] == "haiku" and call["system"] == ""
    said = [m.metadata["model_response"] for m in b.messages if "model_response" in m.metadata]
    assert [one["total_cost_usd"] for one in said] == [0.25, 0.25]


@pytest.mark.asyncio
async def test_each_call_of_codex_is_the_conversation_as_it_stands(codex, tmp_path):
    b = Branch(chat_model=iModel(model="codex/gpt-6-luna", cli=str(tmp_path / "codex")))
    await b.chat_and_record("one")
    assert await b.chat_and_record("two") == f"{TOLD} 2"
    one, _, two, _ = (m.rendered for m in b.messages)
    assert [call["prompt"] for call in codex] == [
        transcript(("USER", one)),
        transcript(("USER", one), ("ASSISTANT", f"{TOLD} 1"), ("USER", two)),
    ]
