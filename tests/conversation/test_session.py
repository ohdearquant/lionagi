"""The Branches of a Session and what is kept of them (ADR-0158 D8, ADR-0162 D5)."""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest

from lionagi._errors import ItemNotFoundError
from lionagi.conversation._messages import _instruction_of
from lionagi.conversation.branch import Branch
from lionagi.conversation.session import Session
from lionagi.protocols.generic.element import Element
from lionagi.protocols.memory import InMemoryStore
from lionagi.protocols.messages import RoledMessage

from ._programs import New, of_1x, user

# written by lionagi 1.5.0: a Session of two Branches, the second of them put first
SAVED = json.loads((Path(__file__).parent / "data" / "session_saved_by_1x.json").read_text())


def names(branches):
    return [branch.name for branch in branches]


def say(branch, text):
    return branch.msgs.add(_instruction_of(instruction=text, sender="user", recipient=branch.id))


def test_every_name_of_the_1x_session_is_here_or_known_to_be_missing():
    new = {name for name in {*dir(Session), *Session.model_fields} if not name.startswith("_")}
    new -= {*dir(Element), *Element.model_fields}
    old = {*of_1x("said_by_1x")["Session"]}
    added = {"store", "before", "after", "befores", "afters", "on", "bus"}
    added |= {"before_model", "model_befores"}
    gone = {"observer", "observe", "route", "emit", "gate", "clear_gate", "authorize", "hooks"}
    gone |= {
        "exchange",
        "send",
        "receive",
        "pop_message",
        "collect",
        "sync",
        "register_participant",
    }
    assert (old - new, new - old) == (gone, added)


def test_an_operation_is_registered_once_by_its_name():
    session = Session()

    @session.operation()
    async def look(topic):
        return f"saw {topic}"

    async def other(topic):
        return f"other {topic}"

    with pytest.raises(ValueError, match="'look' is already registered"):
        session.register_operation("look", other)
    with pytest.raises(ValueError, match="'plain' must be an async function"):
        session.register_operation("plain", lambda: None)
    branch = Branch()
    assert branch.get_operation("look") is None
    session.include_branches(branch)
    ask = session.run_operation
    assert asyncio.run(ask("look", branch=branch, topic="it")) == "saw it"
    session.register_operation("look", other, update=True)
    assert asyncio.run(ask("look", branch=branch.id, topic="it")) == "other it"
    assert asyncio.run(ask("look", topic="it")) == "other it"
    assert asyncio.run(branch.get_operation("look")("it")) == "other it"
    assert branch.get_operation("communicate") == branch.communicate
    assert branch.get_operation("other") is None
    with pytest.raises(ValueError, match="Unknown operation: 'nothing'"):
        asyncio.run(ask("nothing"))
    session.remove_branch(branch)
    assert branch.get_operation("look") is None


@pytest.mark.parametrize(
    "name",
    ["communicate", "clone", "after", "before", "before_model", "chat_model", "name", "_messages"],
)
def test_an_operation_may_not_have_a_name_of_the_branch(name):
    session = Session()

    async def mine():
        return "mine"

    for update in (False, True):
        with pytest.raises(ValueError, match=f"'{name}' would never run"):
            session.register_operation(name, mine, update=update)
        with pytest.raises(ValueError, match=f"'{name}' would never run"):
            session.operation(name, update=update)(mine)
    assert not session._operations


# the Branches


def test_a_session_begins_with_a_branch_that_has_what_the_session_has():
    session = Session()
    (branch,) = session.branches
    assert session.default_branch is branch and session.name == "Session"
    assert branch.user == session.id and branch._owning_session_id == session.id
    assert branch.memory is session.memory


def test_the_branches_given_are_the_ones_it_has():
    one, two = Branch(name="one"), Branch(name="two")
    session = Session(branches=[one, two], user="someone")
    assert list(session.branches) == [one, two] and session.default_branch is one
    assert {one.user, two.user} == {session.id}

    three = Branch(name="three")
    session = Session(branches=(Branch(name="four"),), default_branch=three)
    assert names(session.branches) == ["four", "three"] and session.default_branch is three
    assert names(Session(branches=[], default_branch=Branch(name="alone")).branches) == ["alone"]
    assert len(Session(branches=[]).branches) == 1


def test_a_memory_may_be_given():
    memory = InMemoryStore()
    session = Session(memory=memory)
    assert session.memory is memory and session.default_branch.memory is memory
    for holder in (session, session.default_branch):
        with pytest.raises(AttributeError):
            holder.memory = InMemoryStore()


def test_a_branch_keeps_the_memory_it_came_with():
    own = InMemoryStore()
    session = Session()
    kept, shared = Branch(memory=own), Branch()
    session.include_branches([kept, shared])
    assert kept.memory is own and shared.memory is session.memory


def test_a_branch_is_in_one_session_at_a_time():
    first, second = Session(), Session()
    branch = first.new_branch(name="mine")
    first.include_branches(branch)  # again, which changes nothing
    assert len(first.branches) == 2
    free = Branch()
    with pytest.raises(ValueError, match="already owned by session"):
        second.include_branches([free, branch])
    with pytest.raises(ValueError, match="already owned by session"):
        Session(branches=[free, branch])
    assert free not in second.branches and free._owning_session_id is None
    assert branch.user == first.id and free.user is None

    first.remove_branch(branch.id)
    second.include_branches(iter([free, branch]))
    assert branch in second.branches and branch.user == second.id
    assert branch.memory is first.memory  # it keeps what it remembers


def test_only_a_branch_is_taken_in():
    session = Session()
    for thing in ("abc", [3], [Branch(), "abc"]):
        with pytest.raises(TypeError, match="a Session holds Branches, not a (str|int)"):
            session.include_branches(thing)
    assert len(session.branches) == 1


async def test_including_and_splitting_wait_for_who_holds_the_branches():
    session = Session()
    branch = Branch()
    async with session._lock:
        waiting = [
            asyncio.create_task(session.ainclude_branches(branch)),
            asyncio.create_task(session.asplit(session.default_branch.id)),
        ]
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(session.branches) == 1
    await asyncio.gather(*waiting)
    assert len(session.branches) == 3 and branch in session.branches


def test_a_session_takes_in_branches_under_one_event_loop_and_then_another():
    session = Session()

    async def three_at_once():
        async with session._lock:
            waiting = [asyncio.create_task(session.ainclude_branches(Branch())) for _ in range(3)]
            await asyncio.sleep(0)
        await asyncio.gather(*waiting)

    asyncio.run(three_at_once())
    asyncio.run(three_at_once())
    assert len(session.branches) == 7


def test_a_new_branch_is_made_as_asked():
    session = Session()
    first = session.default_branch
    messages = list(Branch(system="Be brief.").messages)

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


def test_a_branch_is_found_by_its_id_or_its_name():
    session = Session()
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


def test_a_branch_that_leaves_takes_its_own():
    session = Session()
    first, second = session.default_branch, session.new_branch()
    say(first, "one")
    session.remove_branch(first)
    assert first.user is None and first._owning_session_id is None
    assert first not in session.branches and session.default_branch is second
    say(first, "two")
    assert len(first.messages) == 2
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


async def test_a_split_is_a_clone_in_the_session():
    session = Session()
    branch = session.default_branch
    say(branch, "one")
    for made in (session.split(branch.id), await session.asplit(branch)):
        assert made is not branch and made in session.branches and made.user == session.id
        (copied,) = made.messages
        assert copied.sender == session.id and copied.recipient == made.id
        assert made.memory is session.memory
    assert len(session.branches) == 3


# finding them


def test_the_branches_are_a_tuple_and_one_is_found_by_get_branch():
    session = Session()
    first, second = session.default_branch, session.new_branch(name="two")
    assert session.branches == (first, second)
    assert session.get_branch(second.id) is second and session.get_branch("two") is second
    assert session.get_branch(str(second.id)) is second
    with pytest.raises(ItemNotFoundError):
        session.get_branch(uuid4())
    with pytest.raises(TypeError):
        session.branches[second.id]
    for gone in (
        "send",
        "receive",
        "pop_message",
        "collect",
        "sync",
        "register_participant",
        "exchange",
    ):
        assert not hasattr(session, gone), gone


@pytest.mark.parametrize(
    "kept",
    [(0, 0), (0,), (), (0, 1, 2), (0, 2)],
    ids=["twice", "one left out", "empty", "one more", "another in its place"],
)
def test_a_saved_order_that_does_not_name_each_branch_once_is_refused(kept):
    session = Session()
    session.new_branch()
    data = session.to_dict(mode="json")
    order = [*data["branches"]["progression"]["order"], str(uuid4())]
    data["branches"]["progression"]["order"] = [order[i] for i in kept]
    with pytest.raises(ValueError, match="each once"):
        Session.from_dict(data)


async def test_a_branch_of_a_session_chats():
    made = New("an answer")
    session = Session(branches=[made.branch])
    assert await session.default_branch.chat("one") == "an answer"
    assert made.sent == [[user(made.sent[0][0]["content"])]]


# all the messages


def test_the_messages_of_the_branches_come_together_each_once():
    session = Session()
    one, two = session.default_branch, session.new_branch()
    assert len(session.concat_messages()) == 0 and len(session.to_df()) == 0
    assert "content" in session.to_df().columns
    texts = [say(one, "first"), say(two, "second"), say(one, "third")]
    two.msgs.add(texts[0])
    ids = [m.id for m in texts]
    assert [m.id for m in session.concat_messages()] == [ids[0], ids[2], ids[1]]
    assert [m.id for m in session.concat_messages([two.id, one])] == [ids[1], ids[0], ids[2]]
    assert [m.id for m in session.concat_messages([one])] == [ids[0], ids[2]]
    assert isinstance(session.concat_messages(), tuple)
    assert all(isinstance(m, RoledMessage) for m in session.concat_messages())
    assert len(session.concat_messages([])) == len(session.to_df([])) == 0  # none is not all
    assert len(session.to_df()) == 3 and len(session.to_df([one.id])) == 2
    with pytest.raises(ValueError, match="Branch does not exist"):
        session.concat_messages([one, Branch()])


# saving


@pytest.mark.parametrize("mode", ["python", "json", "db"])
def test_a_session_is_read_back(mode):
    third, second = Branch(name="third"), Branch(name="second")
    session = Session(
        name="work",
        user="someone",
        metadata={"note": "kept"},
        branches=[third, second, Branch()],
        default_branch=second,
    )
    say(second, "one")
    data = json.loads(json.dumps(session.to_dict(mode=mode), default=str))
    read = Session.from_dict(data)
    assert (read.id, read.name, read.user) == (session.id, "work", "someone")
    assert read.metadata == {"note": "kept"}
    assert names(read.branches) == ["third", "second", None]
    assert [b.id for b in read.branches] == [b.id for b in session.branches]
    assert isinstance(read.branches, tuple)
    assert type(read.default_branch) is Branch and read.default_branch.id == second.id
    assert read.default_branch is read.branches[1] and len(second.messages) == 1
    assert [m.id for m in read.default_branch.messages] == [m.id for m in second.messages]
    # every way to write it holds the same
    saved = session.to_dict(mode="json")
    for text in (
        session.to_json(),
        session.model_dump_json(),
        json.dumps(session.model_dump(mode="json")),
    ):
        assert json.loads(text)["branches"] == saved["branches"]
        again = Session.from_json(text)
        assert again.branches == session.branches and again.default_branch == second
        assert again.to_dict(mode="json") == saved
    # as often as it is read, it is the same
    assert Session.from_dict(json.loads(json.dumps(read.to_dict(), default=str))).branches == (
        read.branches
    )


def test_the_branches_are_left_out_of_what_is_written_when_that_is_asked():
    session = Session()
    assert "branches" in session.model_dump() and "branches" in session.model_dump(
        include={"branches"}
    )
    assert set(session.model_dump(include={"name"})) == {"name"}
    assert "branches" not in session.model_dump(exclude={"branches"})
    assert "branches" not in session.to_dict(exclude={"branches"})
    assert "branches" not in session.model_dump(exclude={"branches": True})


@pytest.mark.parametrize(
    "write",
    [
        lambda s, **kw: s.model_dump(**kw),
        lambda s, **kw: json.loads(s.model_dump_json(**kw)),
        lambda s, **kw: s.to_dict(mode="json", **kw),
    ],
    ids=["model_dump", "model_dump_json", "to_dict"],
)
def test_include_and_exclude_choose_parts_of_the_branches(write):
    session = Session(branches=[Branch(name="a", system="first"), Branch(name="b", system="other")])

    def branches(**kw):
        return write(session, **kw)["branches"]

    left = branches(exclude={"branches": {"collections": {0: {"messages", "system"}}}})
    assert "first" not in str(left) and "other" in str(left)
    assert names(session.branches) == [b["name"] for b in left["collections"]]
    assert left["progression"] == branches()["progression"]
    assert "first" in str(branches())

    only = {"metadata": True, "branches": {"collections": {"__all__": {"name"}}}}
    assert branches(include=only) == {"collections": [{"name": "a"}, {"name": "b"}]}
    only["branches"] = {"progression"}
    assert set(branches(include=only)) == {"progression"}


def test_two_branches_of_one_name_are_both_read_back():
    session = Session(branches=[Branch(name="same"), Branch(name="same")])
    read = Session.from_dict(session.to_dict(mode="json"))
    assert names(read.branches) == ["same", "same"] and read.branches == session.branches
    assert read.get_branch("same") is read.branches[0]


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


@pytest.mark.parametrize("form", ["json", "db"])
def test_what_a_1x_session_held_in_fields_that_are_gone_is_in_its_metadata(form):
    saved = SAVED[form] | {"content": {"plan": "b"}, "embedding": [0.5, 1.0]}
    assert {"content", "embedding"} <= set(SAVED[form])  # both empty, as 1.x wrote them
    read = Session.from_dict(saved)
    assert read.metadata == {"note": "kept", "content": {"plan": "b"}, "embedding": [0.5, 1.0]}
    assert not {"content", "embedding"} & set(read.to_dict())
    assert Session.from_dict(read.to_dict()).metadata == read.metadata
    # and the dict it was read from is as it was
    assert saved["embedding"] == [0.5, 1.0]


def test_metadata_of_the_same_name_as_a_1x_field_of_a_session_stays_as_it_is():
    saved = SAVED["json"] | {"content": {"plan": "b"}, "metadata": {"content": "mine"}}
    assert Session.from_dict(saved).metadata == {"content": "mine", "content_1x": {"plan": "b"}}


@pytest.mark.parametrize("metadata", [5, 0, "", "not a mapping", [1]])
def test_a_1x_field_beside_metadata_that_is_no_mapping_is_refused(metadata):
    saved = SAVED["json"] | {"content": {"plan": "b"}, "metadata": metadata}
    with pytest.raises(ValueError, match="^saved metadata must be a mapping, got (int|str|list)$"):
        Session.from_dict(saved)


def test_who_the_user_is_is_written_as_text():
    who = uuid4()
    assert Session(user=who).to_dict()["user"] == str(who)
    assert Session().to_dict()["user"] is None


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
