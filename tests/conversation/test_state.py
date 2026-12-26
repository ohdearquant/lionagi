"""What a Branch holds beside its messages, and what it tells a Session of (ADR-0158 D8)."""

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from lionagi.conversation._budget import TokenBudget, context_window
from lionagi.conversation.branch import Branch
from lionagi.conversation.model import iModel
from lionagi.hooks.bus import HookBus
from lionagi.hooks.persist import route_message_persistence, unroute_message_persistence
from lionagi.ln.types import Operable, Spec
from lionagi.protocols.action.lion_tool import LionTool
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.generic import Element, Progression
from lionagi.protocols.memory import InMemoryStore
from lionagi.runtime.record import IMAGE_TOKENS
from lionagi.service import token_budget
from lionagi.session.branch import Branch as OldBranch
from lionagi.session.capabilities import CAP_BEGIN, CAP_END
from lionagi.session.control import LoopDirective

from ._programs import IMAGE, New, Old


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


def test_every_name_of_the_1x_branch_is_here_or_known_to_be_missing():
    old, new = (
        {name for name in dir(kind) if not name.startswith("_")} - set(dir(Element))
        for kind in (OldBranch, Branch)
    )
    operations = {
        "ReAct",
        "ReActStream",
        "act",
        "communicate",
        "get_operation",
        "interpret",
        "operate",
        "parse",
        "run",
    }
    assert old - new == operations | {"acts", "connect"}


# tools and memory


def test_tools_are_kept_by_name(program):
    branch = program(tools=[read_file]).branch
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


def test_a_branch_has_a_memory(program):
    given = InMemoryStore()
    assert program(memory=given).branch.memory is given
    branch = program().branch
    assert isinstance(branch.memory, InMemoryStore) and branch.memory is branch.memory


# what a Session hears


class Observer:
    def __init__(self, allows=True):
        self.told, self.allows = [], allows

    async def emit(self, event):
        await asyncio.sleep(0)
        self.told.append(event)
        return ["heard"]

    async def authorize(self, action):
        return self.allows


async def test_a_branch_in_no_session_tells_nobody_and_has_no_gate(program):
    branch = program().branch
    branch.msgs.add_message(instruction="one", sender="user", recipient=branch.id)
    await branch.drain_signals()
    assert await branch.emit(object()) == [] and await branch.authorize(object()) is True


async def test_an_observer_hears_of_each_message(program):
    branch = program().branch
    branch._observer = observer = Observer(allows=False)
    for text in ("one", "two"):
        branch.msgs.add_message(instruction=text, sender="user", recipient=branch.id)
    assert observer.told == []  # beside the call that adds it
    await branch.drain_signals()
    assert [s.data.content.instruction for s in observer.told] == ["one", "two"]
    assert await branch.emit("an event") == ["heard"] and observer.told[-1] == "an event"
    assert await branch.authorize("an action") is False


def test_a_message_added_where_no_loop_runs_is_kept_and_not_told():
    branch = Branch(chat_model="openai/m")
    branch._observer = observer = Observer()
    branch.msgs.add_message(instruction="one", sender="user", recipient=branch.id)
    assert len(branch.messages) == 1 and observer.told == []


async def test_signals_that_were_heard_are_let_go():
    branch = Branch(chat_model="openai/m")
    branch._observer = Observer()
    branch.msgs.add_message(instruction="one", sender="user", recipient=branch.id)
    assert len(branch._signal_tasks) == 1
    await branch.drain_signals()
    await asyncio.sleep(0)
    assert not branch._signal_tasks


async def test_an_event_may_be_logged_as_it_is_told(program):
    branch = program().branch
    event = Element(metadata={"a": 1})
    assert await branch.emit_and_log(event) == [] and len(branch.logs) == 1


async def test_what_a_branch_says_may_be_kept_through_a_hook_bus(program):
    branch, session, kept = program().branch, SimpleNamespace(hooks=HookBus()), []

    async def keep(message):
        kept.append(message)

    async def say(text):
        return await branch.msgs.a_add_message(instruction=text, sender="user", recipient=branch.id)

    handler = route_message_persistence(session, branch, keep)
    said = await say("one")
    assert kept == [said]
    unroute_message_persistence(branch, handler)
    await say("two")
    assert kept == [said]


async def test_a_branch_may_leave_its_hook_bus():
    branch, bus = Branch(chat_model="openai/m"), HookBus()
    branch.attach_hook_bus(bus)
    assert branch._hooks is bus
    branch.attach_hook_bus(None)
    assert branch._hooks is None
    await branch._persist_via_bus(object())  # with no bus, nowhere to tell


# what an operation is told while it runs


def test_a_directive_is_read_once_and_the_last_one_stands(program):
    branch = program().branch
    assert branch.poll_control() is None
    first, last = list(LoopDirective)[:2]
    branch.control(first)
    branch.control(last, reason="enough")
    left = branch.poll_control()
    assert (left.directive, left.reason) == (last, "enough") and branch.poll_control() is None


class Finding(BaseModel):
    claim: str


GRANT = Operable((Spec(Finding, name="finding"),), name="Grant")


@pytest.mark.parametrize("system", [None, "Be brief."])
def test_the_model_is_told_what_it_may_emit(program, system):
    branch = program(system=system).branch
    branch.msgs.add_message(instruction="one", sender="user", recipient=branch.id)
    branch.metadata["current_progression"] = Progression(order=list(branch.msgs.progression))
    for _ in range(2):  # the second time in the place of the first
        branch.grant_capabilities(GRANT)
        text = branch.system.content.system_message
        assert branch.capabilities is GRANT and "finding" in text
        assert (text.count(CAP_BEGIN), text.count(CAP_END)) == (1, 1)
        assert text.startswith(system or CAP_BEGIN)
        assert branch.progression[0] == branch.system.id and len(branch.progression) == 2
    branch.revoke_capabilities()
    assert branch.capabilities is None
    text = branch.system.content.system_message
    assert text == (system or text) and CAP_BEGIN not in text


def test_a_grant_may_leave_the_prompt_as_it_is(program):
    branch = program().branch
    branch.grant_capabilities(GRANT, prompt=False)
    assert branch.capabilities is GRANT and branch.system is None
    branch.revoke_capabilities()
    assert branch.capabilities is None and branch.system is None
    branch.capabilities = GRANT
    assert branch.capabilities is GRANT


def test_a_prompt_that_speaks_of_the_mark_is_kept():
    text = f"Never write {CAP_BEGIN} yourself."
    branch = Branch(system=text, chat_model="openai/m")
    branch.revoke_capabilities()
    assert branch.system.content.system_message == text


# how much of the model's window is taken


def test_a_budget_counts_what_1x_counts(monkeypatch):
    # 1.x reads the window of a model through lionhub
    monkeypatch.setattr(token_budget, "get_context_window", lambda branch: 128_000)
    counted = []
    for kind, count in (
        (Old, token_budget.get_token_budget),
        (New, lambda branch: branch.token_budget),
    ):
        branch = kind(system="Be brief.").branch
        branch.msgs.add_message(instruction="one two three", sender="user", recipient="user")
        branch.msgs.add_message(assistant_response="four", sender="user", recipient="user")
        counted.append((count(branch).used, count(branch).limit))
    assert counted[0] == counted[1] and counted[0][0] > 0


def test_a_budget_leaves_out_what_the_view_hides():
    branch = Branch(system="Be brief.", chat_model="openai/gpt-4.1-mini")
    alone = branch.token_budget
    said = branch.msgs.add_message(instruction="one", sender="user", recipient=branch.id)
    assert branch.token_budget.used > alone.used > 0
    branch.metadata["current_progression"] = Progression(order=[branch.system.id, uuid.uuid4()])
    assert branch.token_budget == alone and said.id in branch.messages
    assert (alone.limit, alone.model) == (1_000_000, "gpt-4.1-mini")


def test_a_picture_counts_for_a_fixed_size():
    big = IMAGE + "A" * 40_000
    branch = Branch(chat_model="openai/m")
    branch.msgs.add_message(instruction="look", images=[big], sender="user", recipient=branch.id)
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
        ("claude_code", "sonnet", 1_000_000),
        ("claude_code", "claude-sonnet-4-5", 200_000),
        ("codex", "o4-mini", 200_000),
        ("deepseek", "deepseek-coder-v2", 128_000),
        ("nvidia_nim", "llama-4-scout", 10_485_760),
        ("perplexity", "sonar-pro-search", 200_000),
        ("gemini", "gemini-2.5-flash", 1_048_576),
        ("gemini_code", "argon", 1_048_576),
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


# the messages as a table, the logs as files


def test_the_messages_as_a_table(program):
    pytest.importorskip("pandas")
    branch = program(system="Be brief.").branch
    said = branch.msgs.add_message(instruction="one", sender="user", recipient=branch.id)
    table = branch.to_df()
    assert len(table) == 2 and "content" in table.columns
    assert len(branch.to_df(progression=Progression(order=[said.id]))) == 1


async def test_the_logs_are_written(program, tmp_path):
    branch = program("an answer", "another").branch
    await branch.chat("one")
    branch.dump_logs(clear=False, persist_path=tmp_path / "a.json")
    await branch.adump_logs(persist_path=tmp_path / "b.json")
    assert len(branch.logs) == 0
    assert (tmp_path / "a.json").read_text() == (tmp_path / "b.json").read_text() != ""


async def test_logs_are_written_at_the_end_of_a_with(tmp_path):
    config = {"persist_dir": str(tmp_path), "auto_save_on_exit": False}
    async with New("an answer", log_config=config).branch as branch:
        await branch.chat("one")
    assert len(branch.logs) == 0 and any(p.is_file() for p in tmp_path.rglob("*"))
    async with New("an answer").branch as branch:
        await branch.chat("one")
    assert len(branch.logs) == 1


# the models by name


async def test_the_models_of_a_branch():
    chat, other = iModel(model="openai/m"), iModel(model="openai/n")
    branch = Branch(chat_model=chat)
    assert branch.mdls.registry == {"chat": chat, "parse": chat}
    branch.mdls.register_imodel("judge", other)
    branch.parse_model = other
    assert branch.mdls.registry == {"chat": chat, "parse": other, "judge": other}
    await branch.mdls.shutdown()
    assert json.dumps(branch.mdls.described())
    with pytest.raises(TypeError, match="a model is an iModel"):
        branch.mdls.register_imodel("judge", 3)
