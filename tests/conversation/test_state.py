"""What a Branch holds beside its messages (ADR-0158 D8)."""

import json
import uuid
from types import SimpleNamespace

import pytest
import tiktoken

from lionagi.conversation import LoopDirective
from lionagi.conversation._budget import TokenBudget, context_window
from lionagi.conversation._messages import _instruction_of
from lionagi.conversation.branch import Branch
from lionagi.conversation.model import iModel
from lionagi.protocols.action.lion_tool import LionTool
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.memory import InMemoryStore
from lionagi.protocols.messages import AssistantResponse
from lionagi.runtime.record import IMAGE_TOKENS

from ._programs import IMAGE, New


def read_file(path: str) -> str:
    """Read a file."""
    return path


class Search(LionTool):
    is_lion_system_tool = False

    def to_tool(self):
        def search(text: str) -> str:
            """Search."""
            return text

        return Tool(func_callable=search)


# tools and memory


def test_tools_are_kept_by_name():
    branch = New(tools=[read_file]).branch
    branch.register_tools([Search, Search()], update=True)
    assert list(branch.tools) == ["read_file", "search"]
    with pytest.raises(ValueError, match="read_file"):
        branch.register_tools(read_file)
    branch.register_tools(read_file, update=True)
    assert branch.tools is branch._action_manager.registry


async def test_a_chat_offers_no_tool():
    made = New("an answer", tools=[read_file])
    assert await made.branch.chat("one") == "an answer"
    assert "read_file" not in str(made.sent)


def test_a_branch_has_a_memory():
    given = InMemoryStore()
    assert New(memory=given).branch.memory is given
    branch = New().branch
    assert isinstance(branch.memory, InMemoryStore) and branch.memory is branch.memory


# what an operation is told while it runs


def test_a_directive_is_read_once_and_the_last_one_stands():
    branch = New().branch
    assert branch.poll_control() is None
    first, last = list(LoopDirective)[:2]
    branch.control(first)
    branch.control(last, reason="enough")
    left = branch.poll_control()
    assert (left.directive, left.reason) == (last, "enough") and branch.poll_control() is None


# how much of the model's window is taken


def test_a_budget_counts_the_messages():
    branch = New(system="Be brief.").branch
    branch.msgs.add(_instruction_of(instruction="one two three", sender="user", recipient="user"))
    branch.msgs.add(
        AssistantResponse(content={"assistant_response": "four"}, sender="user", recipient="user")
    )
    shown = ["Be brief.", "Instruction: one two three", "four"]
    assert [message.rendered.strip() for message in branch.messages] == shown
    count = tiktoken.get_encoding("o200k_base").encode
    seen = sum(len(count(message.rendered)) for message in branch.messages)
    assert (branch.token_budget.used, branch.token_budget.limit) == (seen, 128_000)


def test_a_budget_leaves_out_what_the_view_hides():
    branch = Branch(system="Be brief.", chat_model="openai/gpt-4.1-mini")
    alone = branch.token_budget
    said = branch.msgs.add(_instruction_of(instruction="one", sender="user", recipient=branch.id))
    assert branch.token_budget.used > alone.used > 0
    branch.metadata["current_progression"] = [branch.system.id, uuid.uuid4()]
    assert branch.token_budget == alone and said.id in branch.msgs
    assert (alone.limit, alone.model) == (1_000_000, "gpt-4.1-mini")


def test_a_picture_counts_for_a_fixed_size():
    big = IMAGE + "A" * 40_000
    branch = Branch(chat_model="openai/m")
    branch.msgs.add(
        _instruction_of(instruction="look", images=[big], sender="user", recipient=branch.id)
    )
    assert IMAGE_TOKENS < branch.token_budget.used < IMAGE_TOKENS + 200


def test_a_budget_says_when_it_runs_out():
    said = [(b.is_warning, b.is_critical) for b in (TokenBudget(n, 100) for n in (69, 70, 90))]
    assert said == [(False, False), (True, False), (True, True)]
    assert (TokenBudget(30, 100).remaining, TokenBudget(130, 100).remaining) == (70, 0)
    assert TokenBudget(1, 0).usage_pct == 0.0


@pytest.mark.parametrize(
    "provider, model, window",
    [
        ("openai", "gpt-4.1-nano", 1_000_000),
        ("openai", "o1-mini-2024", 128_000),  # the longer of two names that fit
        ("anthropic", "claude-opus-4-7", 1_000_000),
        ("anthropic", "claude-opus-5-6", 1_000_000),
        ("anthropic", "claude-sonnet-5-6", 1_000_000),
        ("anthropic", "claude-opus-4-1-20250805", 200_000),
        ("anthropic", "claude-sonnet-4-20250514", 200_000),
        ("anthropic", "claude-3-7-sonnet-latest", 200_000),
        ("openrouter", "anthropic/claude-sonnet-5.6", 1_000_000),
        ("openrouter", "anthropic/claude-opus-4.6", 1_000_000),
        ("openrouter", "anthropic/claude-opus-4-6", 1_000_000),
        ("openrouter", "anthropic/claude-sonnet-4.5", 200_000),
        ("openrouter", "anthropic/claude-3.7-sonnet", 200_000),
        ("claude_code", "sonnet", 1_000_000),
        ("claude_code", "claude-sonnet-4-5", 200_000),
        ("codex", "o4-mini", 200_000),
        ("deepseek", "deepseek-coder-v2", 128_000),
        ("nvidia_nim", "llama-4-scout", 10_485_760),
        ("perplexity", "sonar-pro-search", 200_000),
        ("gemini", "gemini-2.5-flash", 1_048_576),
        ("claude_code", "claude-haiku-5-5", 1_000_000),  # by its name, not by the word in it
        ("groq", "gemma2-9b-it", 8_192),
        ("openrouter", "openai/gpt-4.1", 1_000_000),
        ("openrouter", "deepseek/deepseek-r1", 64_000),  # from the table of another
        ("mine", "nobody-knows", 128_000),
        (None, None, 128_000),
    ],
)
def test_the_window_of_a_model(provider, model, window):
    assert context_window(SimpleNamespace(provider=provider, model=model)) == window


def test_a_ceiling_given_is_the_window():
    assert context_window(iModel(model="openai/gpt-4.1", max_input_tokens=9_000)) == 9_000
    assert context_window(lambda view: "") == 128_000


# the messages as a table


def test_the_messages_as_a_table():
    pytest.importorskip("pandas")
    branch = New(system="Be brief.").branch
    said = branch.msgs.add(_instruction_of(instruction="one", sender="user", recipient=branch.id))
    table = branch.to_df()
    assert len(table) == 2 and "content" in table.columns
    assert len(branch.to_df(progression=[said.id])) == 1


# the models by name


async def test_the_models_of_a_branch():
    chat, other = iModel(model="openai/m"), iModel(model="openai/n")
    branch = Branch(chat_model=chat)
    assert branch.chat_model is branch.parse_model is chat
    branch.mdls.register_imodel("judge", other)
    branch.parse_model = other
    assert branch.mdls._held == {"chat": chat, "parse": other, "judge": other}
    assert json.dumps(branch.mdls.described())
    with pytest.raises(TypeError, match="a model is an iModel"):
        branch.mdls.register_imodel("judge", 3)
