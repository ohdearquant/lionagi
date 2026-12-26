"""The tools lionagi ships are put on a Branch as they are on an actor (ADR-0159 Amendment 6)."""

import json

import pytest

from lionagi.conversation import Branch
from lionagi.handlers import BUILTIN, builtin, web
from lionagi.handlers.web import Hit
from lionagi.protocols.messages import ActionResponse
from lionagi.runtime import Actor

from ._programs import New, echo


class Pages:
    """A search provider that knows one page."""

    def __init__(self):
        self.asked = []

    async def search(self, req):
        self.asked.append(req.query)
        return [Hit(title="Lions", url="https://lions.example", snippet="They sleep.")]


async def output(branch, name, **arguments):
    request = {"function": name, "arguments": arguments}
    [answer] = await branch.act(request, suppress_errors=False)
    return answer.output


def test_a_branch_has_exactly_the_tools_that_are_named(tmp_path):
    branch = Branch(chat_model=echo)
    assert builtin(branch, tmp_path, enable=[]) == frozenset() == web(branch)
    assert not branch.tools
    assert builtin(branch, tmp_path, enable=["read", "edit"]) == {"read", "edit"}
    assert web(branch, Pages()) == {"web_search"}
    assert web(branch, fetch=True) == {"web_fetch"}
    assert set(branch.tools) == {"read", "edit", "web_search", "web_fetch"}


async def test_each_file_tool_works_on_a_branch(tmp_path):
    (tmp_path / "notes.txt").write_text("one\ntwo\n")
    branch = Branch(chat_model=echo)
    assert builtin(branch, tmp_path, enable=[*BUILTIN, "bash"]) == {*BUILTIN, "bash"}
    assert "two" in await output(branch, "read", path="notes.txt")
    assert await output(branch, "list_dir", path=".") == ["notes.txt"]
    assert "lines 2-2 of 2" in await output(branch, "read_lines", path="notes.txt", start=2, end=2)
    await output(branch, "edit", path="notes.txt", old="two", new="three")
    assert (tmp_path / "notes.txt").read_text() == "one\nthree\n"
    ran = await output(branch, "bash", command="cat notes.txt")
    assert (ran["rc"], ran["stdout"]) == (0, "one\nthree\n")
    with pytest.raises(PermissionError, match="outside"):
        await output(branch, "read", path="../elsewhere.txt")


async def test_a_run_offers_the_tools_by_the_names_that_were_returned(tmp_path):
    (tmp_path / "notes.txt").write_text("Look for lions.")
    pages = Pages()
    program = New(
        '<lact a>read(path="notes.txt")</lact>',
        '<lact b>web_search(query="lions")</lact>',
        "Asleep.",
    )
    names = builtin(program.branch, tmp_path, enable=["read"]) | web(program.branch, pages)
    said = [m async for m in program.branch.run("What do lions do?", tools=names)]
    assert said[-1].content.assistant_response == "Asleep."
    results = [str(m.content.output) for m in said if isinstance(m, ActionResponse)]
    assert [w in r for w, r in zip(("Look for", "They sleep"), results, strict=True)] == [True] * 2
    assert pages.asked == ["lions"]


async def test_operate_offers_them_too():
    pages = Pages()
    asked = [{"function": "web_search", "arguments": {"query": "lions"}}]
    program = New(json.dumps({"action_required": True, "action_requests": asked}))
    names = web(program.branch, pages)
    await program.branch.operate(instruction="What do lions do?", tools=list(names), actions=True)
    assert pages.asked == ["lions"]


@pytest.mark.parametrize("kind", ["actor", "Branch"])
def test_a_name_another_tool_holds_is_refused_and_nothing_is_registered(tmp_path, kind):
    def read(path: str) -> str:
        """The program's own."""

    def web_search(query: str) -> str:
        """The program's own."""

    if kind == "Branch":
        host = Branch(chat_model=echo, tools=[read, web_search])
        held = host.tools
    else:
        from lionagi.handlers import function_handler

        host = Actor("a")
        for function in (read, web_search):
            host.register(function_handler(function))
        held = host.handlers
    before = dict(held)
    with pytest.raises(ValueError, match=f"another tool on this {kind} is named 'read'"):
        builtin(host, tmp_path, enable=["list_dir", "read"])
    with pytest.raises(ValueError, match=f"another tool on this {kind} is named 'web_search'"):
        web(host, Pages(), fetch=True)
    assert dict(held) == before


async def test_a_second_call_points_the_tools_somewhere_else(tmp_path):
    branch = Branch(chat_model=echo)
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "f.txt").write_text(name)
        builtin(branch, tmp_path / name, enable=["read"])
        assert await output(branch, "read", path="f.txt") == name
    first, second = Pages(), Pages()
    web(branch, first)
    web(branch, second)
    await output(branch, "web_search", query="q")
    assert (first.asked, second.asked) == ([], ["q"])
