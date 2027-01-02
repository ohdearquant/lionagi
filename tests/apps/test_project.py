"""A directory's profiles and flows, and what ran (ADR-0167 D2)."""

import asyncio
import re
from pathlib import Path

import pytest

from lionagi import _paths
from lionagi.project import TOOLS, Project, ProjectError
from lionagi.runtime import Kind, StoreError
from lionagi.runtime.flow import FlowError
from tests.apps.projects import profile, project_at


@pytest.fixture
def project(tmp_path):
    with Project(project_at(tmp_path)) as made:
        yield made


async def test_a_run_gives_its_answer_and_is_kept(project):
    opened, said = [], []
    run = await project.run("hi", "plain", opened=opened.append, say=said.append)
    row = await project.result(run.id)
    assert (row["output"], row["outcome"], row["profile"]) == ("Hi.", "success", "plain")
    assert opened == [run.id] and [e.seq for e in said] == list(range(len(run.record)))
    assert [r["id"] for r in await project.runs()] == [run.id]


async def test_a_profiles_tools_work_in_the_directory(project):
    run = await project.run("read", "reader")
    assert (await project.result(run.id))["output"] == "It says hello."
    (read,) = [e for e in run.record if e.kind is Kind.RESULT]
    assert read.content.ok and "hello" in read.content.preview(100)


async def test_a_profile_that_names_no_tool_has_none(tmp_path):
    profile(tmp_path, "p", '<lact a>read(path="a.txt")</lact>')
    with Project(tmp_path) as project:
        run = await project.run("read", "p")
        assert not [e for e in run.record if e.kind is Kind.RESULT]


async def test_a_flow_runs_its_steps_and_each_is_a_run(project):
    opened = []
    ended = await project.flow("f", {"topic": "t"}, opened=lambda what, id: opened.append(id))
    row = await project.result(ended.id)
    assert row["output"] == [{"r": 1}, {"r": 2}] and opened[0] == ended.id
    assert [(s["name"], s["inputs_from"]) for s in row["steps"]] == [
        *(("plan", []), ("work[0]", ["plan"]), ("work[1]", ["plan"]))
    ]
    assert {s["run_id"] for s in row["steps"]} == set(opened[1:])
    before = await project.run("hi", "plain")
    assert [r["id"] for r in await project.runs()] == [
        before.id,
        ended.id,
    ]  # its steps are under it
    assert [r["id"] for r in await project.runs(1)] == [before.id]


async def test_a_flow_with_a_profile_that_is_missing_does_not_start(project):
    path = project.folder / "flows.toml"
    path.write_text(path.read_text().replace("profile = 'work'", "profile = 'gone'"))
    with pytest.raises(ProjectError, match="gone"):
        await project.flow("f", {"topic": "t"})
    with pytest.raises(FlowError):
        await project.flow("g")
    assert await project.runs() == []


async def test_a_conversation_goes_on_from_an_earlier_one(project):
    def asks(*messages):
        left = iter([*messages, None])

        async def ask():
            return next(left)

        return ask

    first = await project.chat(asks("one"), "plain")
    second = await project.chat(asks("two"), "plain", resume=first.id)
    said = [e.content for e in second.record if e.kind in (Kind.INPUT, Kind.TEXT)]
    assert said == ["one", "Hi.", "two", "Two."]
    assert second.replays == first.id  # and what it goes on from is not written twice
    assert [e.content for e in await project.store.history(second.id)] == [
        e.content for e in second.record
    ]
    assert await project.chat(asks(), "plain") is None
    with pytest.raises(StoreError):
        await project.chat(asks("x"), "plain", resume="gone")


async def test_a_run_that_is_cancelled_is_closed(project):
    opened = asyncio.Event()
    task = asyncio.create_task(project.run("go", "slow", opened=lambda _: opened.set()))
    await opened.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (row,) = await project.runs()
    assert row["outcome"] not in (None, "success") and row["ended"]


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("[profile.p]\nmodle = 'x'", "'modle'"),
        ("[profile.p]\nmodel = 3", "model is"),
        ("[profile.p]\ntools = ['raed']", "tools is"),
        ("[profiles.p]\nmodel = 'x'", "nothing else"),
        ("[profile]\nmodel = 'x'", "nothing else"),
        ("[profile.p", "profiles.toml"),
    ],
)
def test_a_file_that_says_something_else_is_refused(tmp_path, text, why):
    (tmp_path / ".lionagi").mkdir()
    (tmp_path / ".lionagi/profiles.toml").write_text(text)
    with Project(tmp_path) as project, pytest.raises(ProjectError, match=why):
        project.profiles()


def test_where_the_files_are(tmp_path):
    with Project(tmp_path) as project:
        assert project.folder == _paths.LIONAGI_HOME and project.profiles() == {}
    (tmp_path / ".lionagi").mkdir()
    with Project(tmp_path) as project:
        assert project.folder == (tmp_path / ".lionagi").resolve()
        assert not any(project.folder.iterdir())  # nothing is made before something runs
        assert project.store
        assert (project.folder / ".gitignore").read_text() == "runs.db*\n"
    with pytest.raises(ProjectError, match="no directory"):
        Project(tmp_path / "gone")


def test_the_files_the_guide_shows_are_read(tmp_path):
    page = (Path(__file__).parents[2] / "docs/api/cli.md").read_text()
    (tmp_path / ".lionagi").mkdir()
    for name, text in re.findall(r"```toml\n# \.lionagi/(\S+)\n(.*?)```", page, re.S):
        (tmp_path / ".lionagi" / name).write_text(text)
    with Project(tmp_path) as project:
        held = project.profiles()
        assert {s.profile for s in project.flows()["review"].steps} <= set(held)
        assert project.cast("reviewer")
    (row,) = [line for line in page.splitlines() if line.startswith("| `tools` ")]
    assert set(re.findall(r"`(\w+)`", row)) - {"tools"} == set(TOOLS)


async def test_the_folder_it_makes_at_home_is_its_owners_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(_paths, "LIONAGI_HOME", tmp_path / "home")
    (tmp_path / "work").mkdir()
    with Project(tmp_path / "work") as project:
        assert await project.runs() == []
    assert (tmp_path / "home").stat().st_mode & 0o777 == 0o700
