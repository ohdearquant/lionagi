"""The release workflow publishes the one commit its source job checked."""

from __future__ import annotations

import base64
import copy
import importlib.util
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "resolve_release", ROOT / "scripts/resolve_release.py"
)
assert SPEC is not None and SPEC.loader is not None
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)

SHA = "a" * 40
OTHER_SHA = "b" * 40
PREFIX = "repos/example/lionagi"
RELEASE = f"{PREFIX}/releases/tags/v2.0.0"
COMMIT = f"{PREFIX}/commits/v2.0.0"
SOURCE = f"{PREFIX}/contents/pyproject.toml?ref={SHA}"


def project(text: str) -> dict[str, str]:
    return {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}


@pytest.fixture
def env():
    return {
        "GITHUB_EVENT_NAME": "release",
        "GITHUB_REPOSITORY": "example/lionagi",
        "GITHUB_REF": "refs/tags/v2.0.0",
        "GITHUB_SHA": SHA,
        "RELEASE_TAG": "v2.0.0",
        "RELEASE_ACTION": "published",
        "RELEASE_ID": "45",
    }


@pytest.fixture
def api():
    return {
        RELEASE: {
            "id": 45,
            "tag_name": "v2.0.0",
            "draft": False,
            "published_at": "2026-01-01T00:00:00Z",
        },
        COMMIT: {"sha": SHA},
        SOURCE: project('[project]\nname = "lionagi"\nversion = "2.0.0"\n'),
    }


def resolve(env, api, asked=None):
    def read(path):
        if asked is not None:
            asked.append(path)
        return copy.deepcopy(api[path])

    return release.resolve(env, read)


def test_a_release_is_its_version_and_its_commit(env, api):
    assert resolve(env, api) == {"version": "2.0.0", "sha": SHA}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GITHUB_EVENT_NAME", "workflow_dispatch"),
        ("RELEASE_ACTION", "edited"),
        ("GITHUB_REF", "refs/heads/main"),
        ("GITHUB_REPOSITORY", "example"),
    ],
)
def test_only_a_published_release_at_its_tag_is_read(env, api, name, value):
    asked: list[str] = []
    with pytest.raises(release.ReleaseError):
        resolve({**env, name: value}, api, asked)
    assert asked == []


@pytest.mark.parametrize("version", ["", "latest", "2.0", "2.0.0/evil", "2.0.0\nsha=x"])
def test_a_tag_that_is_no_version_is_refused_before_anything_is_read(env, api, version):
    asked: list[str] = []
    tag = f"v{version}"
    with pytest.raises(release.ReleaseError, match="version must"):
        resolve({**env, "RELEASE_TAG": tag, "GITHUB_REF": f"refs/tags/{tag}"}, api, asked)
    assert asked == []


@pytest.mark.parametrize(
    ("path", "answer", "said"),
    [
        (RELEASE, {"draft": True}, "published GitHub release"),
        (RELEASE, {"published_at": None}, "published GitHub release"),
        (RELEASE, {"tag_name": "v9.9.9"}, "published GitHub release"),
        (RELEASE, {"id": 46}, "identity changed"),
        (COMMIT, {"sha": "a" * 39}, "full commit SHA"),
        (COMMIT, {"sha": OTHER_SHA}, "moved away"),
        (SOURCE, {"encoding": "none"}, "metadata is unavailable"),
        (SOURCE, project('[project]\nname = "lionagi"\nversion = "1.9.0"\n'), "do not match"),
        (SOURCE, project('[project]\nname = "other"\nversion = "2.0.0"\n'), "do not match"),
    ],
)
def test_a_release_that_does_not_name_its_source_is_refused(env, api, path, answer, said):
    api[path] |= answer
    with pytest.raises(release.ReleaseError, match=said):
        resolve(env, api)


def test_a_failed_request_keeps_what_the_command_said(monkeypatch):
    done = subprocess.CompletedProcess([], 3, stdout="", stderr="gh: not logged in\n")
    monkeypatch.setattr(release.subprocess, "run", lambda *a, **k: done)
    with pytest.raises(release.ReleaseError, match="gh exited 3: gh: not logged in"):
        release.github_json("x")


def test_what_the_workflow_reads_and_how_a_refusal_is_said(env, monkeypatch, tmp_path, capsys):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setattr(release, "resolve", lambda env: {"version": "2.0.0", "sha": SHA})
    assert release.main() == 0
    assert (tmp_path / "output").read_text() == f"version=2.0.0\nsha={SHA}\n"

    def refused(env):
        raise release.ReleaseError("release tag moved")

    def broken(env):
        raise KeyError("content")

    monkeypatch.setattr(release, "resolve", refused)
    assert release.main() == 1
    assert "::error::release tag moved" in capsys.readouterr().err
    monkeypatch.setattr(release, "resolve", broken)
    assert release.main() == 1
    assert "::error::KeyError" in capsys.readouterr().err


@pytest.fixture(scope="module")
def workflow():
    return yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())


def test_only_a_published_release_is_built(workflow):
    # YAML reads `on` as true. A manual run is for the copy of this workflow on release/1.x.
    assert workflow[True] == {"release": {"types": ["published"]}, "workflow_dispatch": None}
    by_hand = workflow["jobs"]["repair-runs-on-1x"]
    assert by_hand["if"] == "github.event_name == 'workflow_dispatch'"
    [step] = by_hand["steps"]
    done = subprocess.run(["bash", "-c", step["run"]], capture_output=True, text=True, check=False)
    assert done.returncode == 1
    assert "release/1.x" in done.stdout
    assert workflow["permissions"] == {"contents": "read"}
    assert "release.tag_name, 'v')" in workflow["jobs"]["source"]["if"]


def test_the_wheel_is_built_from_the_commit_that_was_tested(workflow):
    jobs = workflow["jobs"]
    assert list(jobs) == ["repair-runs-on-1x", "source", "test", "deploy"]
    assert jobs["source"]["outputs"] == {
        "version": "${{ steps.release.outputs.version }}",
        "sha": "${{ steps.release.outputs.sha }}",
    }
    assert jobs["test"]["needs"] == "source"
    assert jobs["deploy"]["needs"] == ["source", "test"]
    # no status function in it, so it runs only when both have succeeded
    assert jobs["deploy"]["if"] == "github.event_name == 'release'"
    versions = [str(v) for v in jobs["test"]["strategy"]["matrix"]["python-version"]]
    assert versions == ["3.11", "3.12", "3.13", "3.14"]
    # the guard comes first, and each job then has the resolved commit
    for name in ("test", "deploy"):
        assert "RESOLVED_SHA" in jobs[name]["steps"][0]["env"]
    checked = jobs["test"]["steps"][2]["run"]
    assert '"$(git rev-parse HEAD)" != "${RESOLVED_SHA}"' in checked
    refs = [s["with"]["ref"] for s in jobs["deploy"]["steps"] if "checkout" in s.get("uses", "")]
    assert refs == ["${{ needs.source.outputs.sha }}"]
    tested = [s["run"] for s in jobs["test"]["steps"] if s.get("name") == "Run tests"]
    assert tested == ["MAXFAIL=0 exec scripts/ci.sh test-python"]


def test_only_the_upload_reads_the_credential(workflow):
    secret = re.compile(r"secrets\.(\w+)")
    readers = {
        (name, step.get("name")): set(secret.findall(str(step)))
        for name, job in workflow["jobs"].items()
        for step in job["steps"]
        if secret.search(str(step))
    }
    assert readers == {
        ("deploy", f"Publish {package} to PyPI"): {"PYPI_API_KEY"}
        for package in ("lionagi", "lionagi-cli", "lionagi-mcp")
    }


@pytest.mark.parametrize("job", ["test", "deploy"])
@pytest.mark.parametrize("sha", ["", "branch-name", "a" * 39, SHA])
def test_a_job_without_the_resolved_commit_stops(workflow, job, sha):
    script = workflow["jobs"][job]["steps"][0]["run"]
    done = subprocess.run(
        ["bash", "-c", script],
        env={"RESOLVED_SHA": sha, "PATH": "/usr/bin:/bin"},
        capture_output=True,
        check=False,
    )
    assert (done.returncode == 0) is (sha == SHA)
