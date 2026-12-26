"""The Branches of a Session, what passes between them and what is kept of them (ADR-0158 D8).

A test that takes `kinds` runs over the Session of lionagi 1.x and over this one.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from lionagi._errors import ItemNotFoundError
from lionagi.conversation.branch import Branch
from lionagi.conversation.session import Session
from lionagi.hooks.bus import HookPoint, HookSignal
from lionagi.protocols.generic import Pile
from lionagi.protocols.graph.node import Node
from lionagi.protocols.memory import InMemoryStore
from lionagi.protocols.messages import RoledMessage
from lionagi.session.branch import Branch as OldBranch
from lionagi.session.exchange import Exchange
from lionagi.session.session import Session as OldSession
from lionagi.session.signal import MessageAdded

from ._programs import New, user

# written by lionagi 1.5.0: a Session of two Branches, the second of them put first
SAVED = json.loads((Path(__file__).parent / "data" / "session_saved_by_1x.json").read_text())


@pytest.fixture(params=[(OldSession, OldBranch), (Session, Branch)], ids=["1.x", "2"])
def kinds(request):
    return SimpleNamespace(Session=request.param[0], Branch=request.param[1])


def names(branches):
    return [branch.name for branch in branches]


def say(branch, text):
    return branch.msgs.add_message(instruction=text, sender="user", recipient=branch.id)


def test_every_name_of_the_1x_session_is_here_or_known_to_be_missing():
    old, new = (
        {name for name in {*dir(kind), *kind.model_fields} if not name.startswith("_")}
        - {*dir(Node), *Node.model_fields}
        for kind in (OldSession, Session)
    )
    assert (old - new, new - old) == (set(), {"store"})


def test_an_operation_is_registered_once_by_its_name(kinds):
    session = kinds.Session()

    @session.operation()
    async def look(topic):
        return f"saw {topic}"

    @session.operation("clone")
    async def other(topic):
        return f"other {topic}"

    with pytest.raises(ValueError, match="'look' is already registered"):
        session.register_operation("look", other)
    with pytest.raises(ValueError, match="'plain' must be an async function"):
        session.register_operation("plain", lambda: None)
    branch = kinds.Branch()
    assert branch.get_operation("look") is None
    session.include_branches(branch)
    ask = session.run_operation
    assert asyncio.run(ask("look", branch=branch, topic="it")) == "saw it"
    session.register_operation("look", other, update=True)
    assert asyncio.run(ask("look", branch=branch.id, topic="it")) == "other it"
    assert asyncio.run(ask("look", topic="it")) == "other it"
    assert asyncio.run(branch.get_operation("look")("it")) == "other it"
    # a method of the Branch goes before a function of that name
    assert branch.get_operation("communicate") == branch.communicate
    assert branch.get_operation("clone") == branch.clone
    assert branch.get_operation("other") is None
    with pytest.raises(ValueError, match="Unknown operation: 'nothing'"):
        asyncio.run(ask("nothing"))
    session.remove_branch(branch)
    assert branch.get_operation("look") is None or kinds.Session is OldSession


# the Branches


def test_a_session_begins_with_a_branch_that_has_what_the_session_has(kinds):
    session = kinds.Session()
    (branch,) = session.branches
    assert session.default_branch is branch and session.name == "Session"
    assert branch.user == session.id and branch._owning_session_id == session.id
    assert branch._observer is session.observer and branch._hooks is None
    assert branch.memory is session.memory and session.exchange.has(branch.id)


def test_the_branches_given_are_the_ones_it_has():
    one, two = Branch(name="one"), Branch(name="two")
    session = Session(branches=[one, two], user="someone")
    assert list(session.branches) == [one, two] and session.default_branch is one
    assert {one.user, two.user} == {session.id}

    three = Branch(name="three")
    pile = Pile(collections=[Branch(name="four")])
    session = Session(branches=pile, default_branch=three)
    assert names(session.branches) == ["four", "three"] and session.default_branch is three
    assert names(Session(branches=[], default_branch=Branch(name="alone")).branches) == ["alone"]
    assert len(Session(branches=[]).branches) == 1


def test_an_exchange_and_a_memory_may_be_given(kinds):
    memory, exchange = InMemoryStore(), Exchange()
    session = kinds.Session(memory=memory, exchange=exchange)
    assert session.memory is memory and session.default_branch.memory is memory
    assert session.exchange is exchange and exchange.has(session.default_branch.id)


def test_a_branch_keeps_the_memory_it_came_with(kinds):
    own = InMemoryStore()
    session = kinds.Session()
    kept, shared = kinds.Branch(memory=own), kinds.Branch()
    session.include_branches([kept, shared])
    assert kept.memory is own and shared.memory is session.memory


def test_a_branch_is_in_one_session_at_a_time(kinds):
    first, second = kinds.Session(), kinds.Session()
    branch = first.new_branch(name="mine")
    first.include_branches(branch)  # again, which changes nothing
    assert len(first.branches) == 2
    free = kinds.Branch()
    with pytest.raises(ValueError, match="already owned by session"):
        second.include_branches([free, branch])
    assert free not in second.branches and free._owning_session_id is None
    assert branch.user == first.id and branch._observer is first.observer

    first.remove_branch(branch.id)
    second.include_branches(iter([free, branch]))
    assert branch in second.branches and branch.user == second.id
    assert branch.memory is first.memory  # it keeps what it remembers


def test_only_a_branch_is_taken_in():
    session = Session()
    for thing in ("abc", [3], [Branch(), OldBranch()]):
        with pytest.raises(TypeError, match="a Session holds Branches, not a (str|int|Branch)"):
            session.include_branches(thing)
    assert len(session.branches) == 1


async def test_including_and_splitting_wait_for_who_holds_the_branches(kinds):
    session = kinds.Session()
    branch = kinds.Branch()
    async with session.branches:
        waiting = [
            asyncio.create_task(session.ainclude_branches(branch)),
            asyncio.create_task(session.asplit(session.default_branch.id)),
        ]
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(session.branches) == 1
    await asyncio.gather(*waiting)
    assert len(session.branches) == 3 and branch in session.branches


def test_a_new_branch_is_made_as_asked(kinds):
    session = kinds.Session()
    first = session.default_branch
    messages = Pile(collections=list(kinds.Branch(system="Be brief.").messages))

    def read_file(path: str) -> str:
        """Read a file."""
        return path

    branch = session.new_branch(name="named", messages=messages, tools=[read_file])
    assert session.default_branch is first and branch in session.branches
    assert branch.name == "named" and len(branch.messages) == 1 and [*branch.tools] == ["read_file"]
    memory = InMemoryStore()
    other = session.new_branch(
        "Be exact.", "boss", True, user="someone", as_default_branch=True, memory=memory
    )
    assert session.default_branch is other and other.memory is memory
    assert other.system.content.system_message == "Be exact." and other.system.sender == "boss"
    assert other.system.content.system_datetime and other.user == session.id
    assert session.new_branch("Be kind.", user="someone").system.sender == "someone"


def test_a_branch_is_found_by_its_id_or_its_name(kinds):
    session = kinds.Session()
    branch = session.new_branch(name="named")
    session.new_branch(name="named")
    for ref in (branch, branch.id, str(branch.id), "named"):
        assert session.get_branch(ref) is branch
    for ref in ("nobody", uuid4()):
        assert session.get_branch(ref, None) is None
        with pytest.raises(ItemNotFoundError, match="not found"):
            session.get_branch(ref)
    session.change_default_branch(branch.id)
    assert session.default_branch is branch
    with pytest.raises(ItemNotFoundError):
        session.change_default_branch(uuid4())


async def test_a_branch_that_leaves_takes_its_own_and_hears_no_more(kinds):
    session = kinds.Session()
    first, second = session.default_branch, session.new_branch()
    bus = session.hooks
    say(first, "one")
    await first.drain_signals()
    heard = []
    session.observe(MessageAdded, handler=lambda event, ctx: heard.append(event))
    session.remove_branch(first)
    assert first._hooks is None and second._hooks is bus and first._observer is None
    assert first.user is None and first._owning_session_id is None
    assert not session.exchange.has(first.id) and session.default_branch is second
    say(first, "two")
    await first.drain_signals()
    assert len(first.messages) == 2 and heard == []
    with pytest.raises(ItemNotFoundError, match="does not exist"):
        session.remove_branch(first.id)

    third, fourth = session.new_branch(as_default_branch=True), session.new_branch()
    fourth.user = "someone"  # by the program, so it stays
    session.remove_branch(fourth)
    assert session.default_branch is third and fourth.user == "someone"
    session.remove_branch(third)
    assert session.default_branch is second
    session.remove_branch(second)
    assert session.default_branch is None and len(session.branches) == 0
    assert session.new_branch() is session.default_branch


async def test_a_split_is_a_clone_in_the_session(kinds):
    session = kinds.Session()
    branch = session.default_branch
    say(branch, "one")
    for made in (session.split(branch.id), await session.asplit(branch)):
        assert made is not branch and made in session.branches and made.user == session.id
        (copied,) = made.messages
        assert copied.sender == session.id and copied.recipient == made.id
        assert made._observer is session.observer and made.memory is session.memory
    assert len(session.branches) == 3


# messages between them


async def test_messages_go_from_one_branch_to_another(kinds):
    session = kinds.Session()
    one, two, three = (
        b.id for b in (session.default_branch, *(session.new_branch() for _ in "ab"))
    )
    session.send(one, two, "to two", "a channel")
    session.send(three, None, "to all")
    assert session.receive(two) == []
    assert await session.collect(one) == 1
    assert [(m.content, m.channel) for m in session.receive(two)] == [("to two", "a channel")]
    assert await session.sync() == 1
    assert [m.content for m in session.receive(two, three)] == ["to all"]
    assert session.pop_message(two, one).content == "to two"
    assert session.pop_message(two, one) is None and len(session.receive(two)) == 1

    outside = uuid4()
    session.register_participant(outside)
    session.send(one, outside, "out")
    await session.sync()
    assert [m.content for m in session.receive(outside)] == ["out"]


# events


async def test_an_event_reaches_who_observes_it(kinds):
    session = kinds.Session()
    heard = []

    @session.observe(str)
    def answer(event, ctx):
        assert ctx is session
        heard.append(event)
        return "answered"

    session.observe(int, handler=lambda event, ctx: heard.append(event))
    session.observe(role="nobody", handler=lambda event, ctx: heard.append("never"))
    assert session.route(lambda event: event == "kept", into="kept") is session.observer
    assert await session.emit("kept") == ["answered"]
    assert await session.default_branch.emit(3) == [None]
    assert heard == ["kept", 3]
    assert [event.data for event in session.observer.stream("kept")] == ["kept"]


async def test_a_message_added_to_a_branch_is_an_event(kinds):
    session = kinds.Session()
    heard = []
    session.observe(MessageAdded, handler=lambda event, ctx: heard.append(event))
    branch = session.new_branch()
    say(branch, "one")
    await branch.drain_signals()
    assert len(heard) == 1


async def test_the_gate_is_asked_for_every_branch(kinds):
    session = kinds.Session()
    branch = session.new_branch()
    assert await session.authorize("anything") and await branch.authorize("anything")
    assert session.gate(lambda action: action != "no") is session.observer
    for asked in (session, branch):
        assert await asked.authorize("yes") and not await asked.authorize("no")
    assert session.clear_gate() is session.observer
    assert await branch.authorize("no")


async def test_the_hook_bus_is_on_every_branch(kinds):
    session = kinds.Session()
    first = session.default_branch
    bus = session.hooks
    assert session.hooks is bus
    assert first._hooks is bus and session.new_branch()._hooks is bus
    heard = []
    session.observe(HookSignal, handler=lambda event, ctx: heard.append(event))
    await bus.emit(HookPoint.SESSION_START, session_id="one")
    assert len(heard) == 1  # its observers hear of the hooks too


async def test_a_branch_of_a_session_chats():
    made = New("an answer")
    session = Session(branches=[made.branch])
    assert await session.default_branch.chat("one") == "an answer"
    assert made.sent == [[user(made.sent[0][0]["content"])]]


# all the messages


def test_the_messages_of_the_branches_come_together_each_once(kinds):
    session = kinds.Session()
    one, two = session.default_branch, session.new_branch()
    assert len(session.concat_messages()) == 0 and len(session.to_df()) == 0
    assert "content" in session.to_df().columns
    texts = [say(one, "first"), say(two, "second"), say(one, "third")]
    two.messages.include(texts[0])
    ids = [m.id for m in texts]
    assert [m.id for m in session.concat_messages()] == [ids[0], ids[2], ids[1]]
    assert [m.id for m in session.concat_messages([two.id, one])] == [ids[1], ids[0], ids[2]]
    assert [m.id for m in session.concat_messages([one])] == [ids[0], ids[2]]
    assert session.concat_messages().item_type == {RoledMessage}
    assert len(session.concat_messages([])) == len(session.to_df([])) == 0  # none is not all
    assert len(session.to_df()) == 3 and len(session.to_df([one.id])) == 2
    with pytest.raises(ValueError, match="Branch does not exist"):
        session.concat_messages([one, kinds.Branch()])


# saving


@pytest.mark.parametrize("mode", ["python", "json", "db"])
def test_a_session_is_read_back(mode):
    session = Session(name="work", user="someone", metadata={"note": "kept"})
    second = session.new_branch(name="second", as_default_branch=True)
    session.new_branch(name="third")
    say(second, "one")
    session.branches.progression.order.reverse()
    data = json.loads(json.dumps(session.to_dict(mode=mode), default=str))
    read = Session.from_dict(data)
    assert (read.id, read.name, read.user) == (session.id, "work", "someone")
    assert read.metadata == {"note": "kept"} and read.branches.id == session.branches.id
    assert names(read.branches) == ["third", "second", None]
    assert [b.id for b in read.branches] == [b.id for b in session.branches]
    assert read.branches.item_type == {Branch}
    assert type(read.default_branch) is Branch and read.default_branch.id == second.id
    assert read.default_branch is read.branches[1] and len(second.messages) == 1
    assert [m.id for m in read.default_branch.messages] == [m.id for m in second.messages]
    assert read.default_branch._observer is read.observer
    # as often as it is read, it is the same
    assert Session.from_dict(json.loads(json.dumps(read.to_dict(), default=str))).branches == (
        read.branches
    )


@pytest.mark.parametrize("form", ["json", "db"])
def test_a_session_saved_by_1x_is_read(form):
    read = Session.from_dict(SAVED[form])
    assert (str(read.id), read.name, read.user) == (SAVED[form]["id"], "saved", "someone")
    assert names(read.branches) == ["second", "first"] and read.metadata == {"note": "kept"}
    # 1.x does not say which was the default
    assert read.default_branch is read.branches[0]
    assert {type(branch) for branch in read.branches} == {Branch}
    assert [branch.chat_model.model for branch in read.branches] == ["gpt-4.1", "gpt-4.1-mini"]
    assert read.get_branch("first").system.content.system_message == "Be brief."
    assert [len(branch.messages) for branch in read.branches] == [1, 2]
    assert Session.from_dict(read.to_dict()).to_dict() == read.to_dict()


def test_who_the_user_is_is_written_as_text(kinds):
    who = uuid4()
    assert kinds.Session(user=who).to_dict()["user"] == str(who)
    assert kinds.Session().to_dict()["user"] is None


def test_a_default_that_is_not_stored_is_the_first():
    data = Session().to_dict() | {"default_branch": str(uuid4())}
    read = Session.from_dict(data)
    assert len(read.branches) == 1 and read.default_branch is read.branches[0]


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"passphrase": "a.secret"}, "a name with no field"),
        ({"name": ["a.secret"]}, "name: Input should be a valid string"),
    ],
)
def test_what_does_not_fit_is_refused_without_its_value(change, says):
    data = Session().to_dict() | change
    with pytest.raises(ValueError, match="The stored session does not validate") as caught:
        Session.from_dict(data)
    assert says in str(caught.value) and "a.secret" not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_a_branch_that_does_not_fit_is_refused_without_its_value():
    data = Session().to_dict()
    data["branches"]["collections"][0]["name"] = ["a.secret"]
    with pytest.raises(ValueError, match="The stored branch does not validate") as caught:
        Session.from_dict(data)
    assert "a.secret" not in str(caught.value)
