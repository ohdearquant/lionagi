"""An argument of a command that its Spec does not read (ADR-0152/C1)."""

import asyncio

import pytest
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from lionagi.runtime import Actor, Profile, RunRequest
from tests.runtime.stores import store as fresh_store
from tests.runtime.test_actor import scripted


class Look(BaseModel):
    path: str
    limit: int = 10


class Ping(BaseModel):
    pass


class Kept(Look):
    model_config = ConfigDict(extra="allow")


class Ignored(Look):
    model_config = ConfigDict(extra="ignore")


class Forbidden(Look):
    model_config = ConfigDict(extra="forbid")


class Older(Look):
    """Takes the name an argument had before."""

    @model_validator(mode="before")
    @classmethod
    def _renamed(cls, given):
        given = dict(given)
        return {"limit": given.pop("most", 10), **given}


class Checked(Look):
    @model_validator(mode="after")
    def _small(self):
        assert self.limit < 100
        return self


class Named(BaseModel):
    path: str = Field(validation_alias=AliasChoices("path", "file"))
    limit: int = Field(default=10, alias="most")


def ran(spec, call, *, language="core", before=None):
    """The result of one call, and the requests its handler was given."""
    actor, given = Actor("a", store=fresh_store()), []

    @actor.handler(spec)
    async def handler(request, _):
        given.append(request)
        return "done"

    if before:
        actor.before(before)
    turn = f"```\nc = {call}\n```" if language == "program" else f"<lact c>{call}</lact>"
    profile = Profile("p", language=language)
    run = asyncio.run(
        actor.run(profile, RunRequest(inputs=("go",), max_turns=2), scripted(turn, "ok"))
    )
    return [e.content for e in run.record if e.kind.name == "RESULT"], given


@pytest.mark.parametrize(
    ("spec", "call", "told"),
    [
        (Look, 'look(path="x", limt=3)', "look has no 'limt'. It takes path, limit"),
        (Look, "look(pth='x', lim=3)", "look has no 'pth', 'lim'. It takes path, limit"),
        (Checked, 'checked(path="x", limt=3)', "checked has no 'limt'. It takes path, limit"),
        (Ping, "ping(now=True)", "ping has no 'now'. It takes none"),
        (Named, 'named(path="x", limit=3)', "named has no 'limit'. It takes path, most"),
        (Forbidden, 'forbidden(path="x", limt=3)', "limt: Extra inputs are not permitted"),
    ],
)
def test_an_argument_no_field_reads_is_told_and_the_command_does_not_run(spec, call, told):
    (result,), given = ran(spec, call)
    assert not given and not result.ok and result.reason == "invalid"
    assert result.error == f"invalid arguments: {told}"


@pytest.mark.parametrize(
    ("spec", "call", "limit"),
    [
        (Look, 'look(path="x", limit=3)', 3),
        (Look, 'look(path="x")', 10),
        (Named, 'named(file="x", most=3)', 3),
        (Older, 'older(path="x", most=3)', 3),
        (Ignored, 'ignored(path="x", limt=3)', 10),
        (Kept, 'kept(path="x", limt=3)', 10),
    ],
)
def test_a_spec_that_reads_it_or_says_what_becomes_of_it_is_asked(spec, call, limit):
    (result,), (request,) = ran(spec, call)
    assert result.ok and (request.path, request.limit) == ("x", limit)
    assert request.model_extra == ({"limt": 3} if spec is Kept else None)


@pytest.mark.parametrize(
    ("change", "limit"), [({"path": "y", "limt": 3}, None), ({"path": "y", "limit": 3}, 3)]
)
def test_the_dict_a_before_hook_gives_is_held_to_the_same(change, limit):
    (result,), given = ran(Look, 'look(path="x")', before=lambda run, la, request: change)
    assert [one.limit for one in given] == ([] if limit is None else [limit])
    assert result.ok is (limit is not None) and result.reason == (None if result.ok else "refused")


def test_a_program_is_told_as_well():
    (result,), given = ran(Look, 'look(path="x", limt=3)', language="program")
    assert not given and "look has no 'limt'. It takes path, limit" in result.error
