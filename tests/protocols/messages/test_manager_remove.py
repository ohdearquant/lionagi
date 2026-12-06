"""MessageManager.remove_messages removes all of the named messages or none of them."""

import pytest

from lionagi._errors import ItemNotFoundError
from lionagi.protocols.generic.progression import Progression
from lionagi.protocols.types import Instruction, MessageManager
from lionagi.service.connections.endpoint import Endpoint
from lionagi.service.connections.endpoint_config import EndpointConfig
from lionagi.service.imodel import iModel
from lionagi.session.branch import Branch


def _add(manager, text):
    return manager.add_message(instruction=text, sender="user", recipient="assistant")


@pytest.fixture
def manager():
    m = MessageManager()
    m.add_message(system="system prompt")
    return m


@pytest.fixture
def rewrites(manager):
    calls = []
    manager._on_pile_rewritten.append(lambda: calls.append(1))
    return calls


def test_removes_the_named_messages_and_keeps_the_rest_in_order(manager, rewrites):
    first, second, third = (_add(manager, t) for t in ("one", "two", "three"))

    manager.remove_messages([first, third])

    assert list(manager.progression) == [manager.system.id, second.id]
    assert first.id not in manager.messages and third.id not in manager.messages
    assert rewrites == [1]


def test_a_single_message_is_accepted(manager, rewrites):
    first, second = _add(manager, "one"), _add(manager, "two")

    manager.remove_messages(second)

    assert list(manager.progression) == [manager.system.id, first.id]
    assert rewrites == [1]


def test_the_system_message_is_refused_and_nothing_changes(manager, rewrites):
    first = _add(manager, "one")
    before = list(manager.progression)

    with pytest.raises(ValueError, match="system message"):
        manager.remove_messages([first, manager.system])

    assert list(manager.progression) == before
    assert first.id in manager.messages
    assert rewrites == []


def test_a_message_not_in_the_pile_is_refused_and_nothing_changes(manager, rewrites):
    first = _add(manager, "one")
    stranger = Instruction(content={"instruction": "never added"})
    before = list(manager.progression)

    with pytest.raises(ItemNotFoundError, match=str(stranger.id)):
        manager.remove_messages([first, stranger])

    assert list(manager.progression) == before
    assert first.id in manager.messages
    assert rewrites == []


def test_an_item_that_is_not_a_message_is_refused_and_nothing_changes(manager, rewrites):
    first = _add(manager, "one")
    before = list(manager.progression)

    with pytest.raises(TypeError, match="Message instances"):
        manager.remove_messages([first, first.id])

    assert list(manager.progression) == before
    assert rewrites == []


def test_an_empty_request_removes_nothing_and_rewrites_nothing(manager, rewrites):
    _add(manager, "one")
    before = list(manager.progression)

    manager.remove_messages([])

    assert list(manager.progression) == before
    assert rewrites == []


def test_a_branch_curated_view_drops_the_removed_messages():
    # A generic endpoint, so building the branch resolves no provider.
    endpoint = Endpoint(
        EndpointConfig(
            name="generic",
            provider="generic",
            endpoint="chat",
            auth_type="none",
            kwargs={"model": "sample-model"},
        )
    )
    branch = Branch(system="system prompt", chat_model=iModel(endpoint=endpoint))
    first, second, third = (_add(branch.msgs, t) for t in ("one", "two", "three"))
    branch.metadata["current_progression"] = Progression(
        order=[branch.system.id, first.id, second.id]
    )

    branch.msgs.remove_messages([second, third])

    assert list(branch.msgs.progression) == [branch.system.id, first.id]
    assert list(branch.metadata["current_progression"]) == [branch.system.id, first.id]
