# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import pytest

from lionagi._errors import ItemNotFoundError
from lionagi.conversation._messages import Messages
from lionagi.protocols.messages import (
    ActionRequest,
    ActionResponse,
    AssistantResponse,
    Instruction,
    System,
)


def _ins(text: str) -> Instruction:
    return Instruction(content={"instruction": text})


def _res(text: str) -> AssistantResponse:
    return AssistantResponse(content={"assistant_response": text})


def test_messages_keep_their_order_and_read_as_tuples():
    a, b, c = _ins("a"), _res("b"), _ins("c")
    msgs = Messages([a, b])
    msgs.add(c)
    assert msgs.messages == (a, b, c)
    assert msgs.progression == (a.id, b.id, c.id)
    assert isinstance(msgs.messages, tuple) and isinstance(msgs.progression, tuple)
    assert len(msgs) == 3 and bool(msgs) and list(msgs) == [a, b, c]


def test_the_saved_order_is_the_order_read_and_names_each_message_once():
    a, b = _ins("a"), _res("b")
    saved = Messages([a, b]).saved(mode="json")
    assert Messages.read(saved).progression == (a.id, b.id)
    saved["progression"]["order"].reverse()
    assert Messages.read(saved).progression == (b.id, a.id)
    # no order at all: the messages in the order of their collection
    assert Messages.read({"collections": saved["collections"]}).progression == (a.id, b.id)
    for order in ([], [str(a.id)], [str(a.id), str(a.id), str(b.id)]):
        with pytest.raises(ValueError, match="does not name the saved messages"):
            Messages.read({**saved, "progression": {"order": order}})
    assert Messages.read({"collections": [], "progression": {"order": []}}).messages == ()


def test_a_message_is_found_by_itself_its_uuid_or_its_string_id():
    a = _ins("a")
    msgs = Messages([a])
    assert msgs.get(a) is a and msgs.get(a.id) is a and msgs.get(str(a.id)) is a
    assert a in msgs and a.id in msgs and str(a.id) in msgs
    assert _ins("other") not in msgs and "not an id" not in msgs and 3 not in msgs


def test_get_of_an_id_not_held_raises_item_not_found():
    with pytest.raises(ItemNotFoundError):
        Messages().get(_ins("a").id)


def test_adding_a_held_message_again_replaces_it_in_its_place():
    a, b = _ins("a"), _res("b")
    msgs = Messages([a, b])
    msgs.add(a)
    assert msgs.progression == (a.id, b.id)
    copy = Instruction.from_dict(a.to_dict())
    assert copy is not a and copy.id == a.id
    msgs.add(copy)
    assert msgs.messages == (copy, b)


def test_the_system_message_is_always_first_and_replaced_in_place():
    a, b = _ins("a"), _res("b")
    first, second = (
        System(content={"system_message": "one"}),
        System(content={"system_message": "two"}),
    )
    msgs = Messages([a, first, b])
    assert msgs.system is first and msgs.progression == (first.id, a.id, b.id)
    msgs.set_system(second)
    assert msgs.system is second and msgs.progression == (second.id, a.id, b.id)
    assert first not in msgs
    msgs.add(first)  # a System given to add is the system message
    assert msgs.system is first and msgs.progression == (first.id, a.id, b.id)


def test_messages_given_a_system_put_it_first():
    a, s = _ins("a"), System(content={"system_message": "s"})
    assert Messages([a], system=s).progression == (s.id, a.id)


def test_remove_gives_the_message_back_and_refuses_the_system_and_strangers():
    a, b, s = _ins("a"), _res("b"), System(content={"system_message": "s"})
    msgs = Messages([s, a, b])
    assert msgs.remove(a.id) is a
    assert msgs.progression == (s.id, b.id)
    with pytest.raises(ValueError, match="system message"):
        msgs.remove(s)
    with pytest.raises(ItemNotFoundError):
        msgs.remove(a)
    assert msgs.progression == (s.id, b.id)


def test_clear_keeps_the_system_message_alone():
    s, a = System(content={"system_message": "s"}), _ins("a")
    msgs = Messages([s, a])
    msgs.clear()
    assert msgs.messages == (s,) and msgs.system is s
    plain = Messages([a])
    plain.clear()
    assert plain.messages == () and not plain


def test_replace_holds_the_given_messages_and_keeps_a_system_they_lack():
    s, a, b = System(content={"system_message": "s"}), _ins("a"), _res("b")
    msgs = Messages([s, a])
    msgs._replace([b])
    assert msgs.messages == (s, b)
    other = System(content={"system_message": "other"})
    msgs._replace([a, other])
    assert msgs.messages == (other, a) and msgs.system is other


def test_reads_by_type_are_exact_and_in_order():
    i1, r1, i2, r2 = _ins("1"), _res("1"), _ins("2"), _res("2")
    req = ActionRequest(content={"function": "f", "arguments": {}})
    out = ActionResponse(
        content={"function": "f", "arguments": {}, "output": 1, "action_request_id": str(req.id)}
    )
    msgs = Messages([i1, r1, req, out, i2, r2])
    assert msgs.instructions == (i1, i2)
    assert msgs.assistant_responses == (r1, r2)
    assert msgs.action_requests == (req,) and msgs.action_responses == (out,)
    assert msgs.last_instruction is i2 and msgs.last_response is r2
    assert Messages().last_instruction is None and Messages().last_response is None


def test_hooks_see_each_addition_and_each_rewrite_and_all_errors_are_raised():
    seen, rewrites = [], []
    msgs = Messages()
    msgs._added.append(seen.append)
    msgs._rewritten.append(lambda: rewrites.append(1))
    a = msgs.add(_ins("a"))
    msgs.set_system(System(content={"system_message": "s"}))
    msgs.remove(a)
    msgs.clear()
    assert seen[0] is a and isinstance(seen[1], System)
    assert len(rewrites) == 3

    def boom(_):
        raise RuntimeError("one")

    def bang(_):
        raise KeyError("two")

    msgs._added[:] = [boom, bang]
    with pytest.raises(BaseExceptionGroup) as raised:
        msgs.add(_ins("b"))
    assert len(raised.value.exceptions) == 2
    assert len(msgs) == 2  # the message is held whatever its hooks do


def test_the_saved_form_reads_back_in_order_and_names_each_message_once():
    s, a, b = System(content={"system_message": "s"}), _ins("a"), _res("b")
    saved = Messages([s, a, b]).saved(mode="json")
    assert saved["progression"] == {"order": [str(s.id), str(a.id), str(b.id)]}
    back = Messages.read(saved)
    assert back.progression == (s.id, a.id, b.id)
    assert back.system is not None and back.system.id == s.id
    assert [type(m) for m in back] == [System, Instruction, AssistantResponse]


def test_the_saved_order_decides_the_order_and_must_name_every_message():
    a, b = _ins("a"), _res("b")
    saved = Messages([a, b]).saved()
    saved["progression"]["order"].reverse()
    assert Messages.read(saved).progression == (b.id, a.id)
    saved["progression"]["order"].pop()
    with pytest.raises(ValueError, match="each once"):
        Messages.read(saved)


def test_read_takes_messages_dicts_or_nothing_and_refuses_the_rest():
    a = _ins("a")
    assert Messages.read(None).messages == ()
    assert Messages.read([a]).messages == (a,)
    assert Messages.read([a.to_dict()]).progression == (a.id,)
    assert Messages.read(Messages([a])).messages == (a,)
    for wrong in ("text", 3, [3]):
        with pytest.raises(TypeError):
            Messages.read(wrong)


def test_add_refuses_what_is_not_a_message():
    with pytest.raises(TypeError):
        Messages().add("text")  # type: ignore[arg-type]


def test_a_hook_that_is_async_is_refused_and_the_coroutine_it_made_is_closed():
    made = []

    async def later():
        pass

    def hook(*_):
        made.append(coroutine := later())
        return coroutine

    msgs = Messages()
    msgs._added.append(hook)
    with pytest.raises(TypeError, match="cannot be async"):
        msgs.add(_ins("a"))
    assert len(msgs) == 1  # the message is held whatever its hooks do
    msgs._added.clear()
    msgs._rewritten.append(hook)
    with pytest.raises(TypeError, match="cannot be async"):
        msgs.clear()
    assert len(made) == 2 and all(c.cr_frame is None for c in made)  # closed, so none warns


def test_a_hook_added_while_the_hooks_run_is_called_from_the_next_message_on():
    msgs, seen = Messages(), []

    def late(message):
        seen.append(("late", message))

    def first(message):
        seen.append(("first", message))
        if late not in msgs._added:
            msgs._added.append(late)

    msgs._added.append(first)
    a, b = msgs.add(_ins("a")), msgs.add(_ins("b"))
    assert seen == [("first", a), ("first", b), ("late", b)]


def test_a_hook_that_adds_a_message_is_told_of_it_and_both_are_held_in_order():
    msgs, seen = Messages(), []
    reply = _res("r")

    def answer(message):
        seen.append(message)
        if message is not reply:
            msgs.add(reply)

    msgs._added.append(answer)
    a = msgs.add(_ins("a"))
    assert msgs.messages == (a, reply)
    assert seen == [a, reply]


def test_context_given_with_an_instruction_is_added_to_its_own_unless_it_replaces_it():
    from lionagi.conversation._messages import _instruction_of

    asked = _instruction_of("q", context=["a"])
    assert list(asked.content.prompt_context) == ["a"]
    assert _instruction_of(asked, context="b") is asked
    assert list(asked.content.prompt_context) == ["a", "b"]
    _instruction_of(asked, context=["c"], handle_context="replace")
    assert list(asked.content.prompt_context) == ["c"]


def test_a_view_kept_in_metadata_follows_a_remove_a_new_system_message_and_a_clear():
    from lionagi.conversation.branch import Branch

    branch = Branch(system="s")
    s = branch.system
    branch.msgs.add(_ins("a"))
    b = branch.msgs.add(_ins("b"))
    branch.metadata["current_progression"] = [s.id, b.id]
    c = branch.msgs.add(_ins("c"))
    assert branch.progression == (s.id, b.id, c.id)
    branch.msgs.remove(b.id)
    assert branch.progression == (s.id, c.id)
    t = System(content={"system_message": "t"})
    branch.msgs.set_system(t)
    assert branch.progression == (t.id, c.id)
    branch.msgs.clear()
    assert branch.progression == (t.id,) == branch.msgs.progression
