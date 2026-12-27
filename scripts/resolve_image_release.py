"""Resolve the released source shared by package and container publication."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

JsonReader = Callable[[str], dict[str, Any]]
_VERSION = re.compile(
    r"[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?"
)
_SHA = re.compile(r"[0-9a-f]{40}")
_FINAL_1X = re.compile(r"1\.([0-9]+)\.([0-9]+)(?:\.post([0-9]+))?")
# PyPI can answer 404 for a version for a while after its upload succeeded,
# until its index serves the new release. Image preparation starts right after
# the upload, so it reads PyPI again on this interval before it gives up.
WHEEL_WAIT_ATTEMPTS = 10
WHEEL_WAIT_INTERVAL_SECONDS = 30


class ReleaseError(ValueError):
    """Publication lacks a verified release or source binding."""


def _read_command(command: list[str]) -> dict[str, Any]:
    result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "no output"
        raise ReleaseError(
            f"release metadata request failed: {command[0]} exited {result.returncode}: {detail}"
        )
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise ReleaseError("release metadata is not an object")
    return value


def github_json(path: str) -> dict[str, Any]:
    return _read_command(["gh", "api", path])


def pypi_json(version: str) -> dict[str, Any]:
    suffix = f"/{version}" if version else ""
    return _read_command(
        [
            "curl",
            "--fail",
            "--silent",
            "--show-error",
            "--retry",
            "2",
            "--max-time",
            "30",
            f"https://pypi.org/pypi/lionagi{suffix}/json",
        ]
    )


def _pages(read: JsonReader, route: str, key: str):
    for page in range(1, 11):
        response = read(f"{route}&per_page=100&page={page}")
        items = response.get(key)
        if not isinstance(items, list):
            raise ReleaseError(f"GitHub response has no {key} list")
        yield from items
        if len(items) < 100:
            return
    raise ReleaseError(
        "release publication history exceeds the resolver's 1,000-item pagination budget"
    )


def _require_published_wheel(read: JsonReader, version: str) -> None:
    package = read(version)
    info = package.get("info")
    if (
        not isinstance(info, dict)
        or info.get("name") != "lionagi"
        or info.get("version") != version
    ):
        raise ReleaseError("PyPI package identity does not match the release version")
    files = package.get("urls")
    if not isinstance(files, list) or any(not isinstance(item, dict) for item in files):
        raise ReleaseError("PyPI did not report a wheel file list")
    if not any(
        item.get("packagetype") == "bdist_wheel" and item.get("yanked") is False for item in files
    ):
        raise ReleaseError("the release has no non-yanked wheel on PyPI")


def newest_1x(releases: Mapping[str, Any]) -> str | None:
    """The newest final 1.x version with a file nobody yanked; only 1.x has an image."""
    found = []
    for version, files in releases.items():
        match = _FINAL_1X.fullmatch(version)
        if match and any(item.get("yanked") is False for item in files):
            found.append((int(match[1]), int(match[2]), int(match[3] or -1), version))
    return max(found)[-1] if found else None


def _await_published_wheel(read: JsonReader, version: str, sleep: Callable[[float], None]) -> None:
    for attempt in range(1, WHEEL_WAIT_ATTEMPTS + 1):
        try:
            _require_published_wheel(read, version)
            return
        except ReleaseError as exc:
            if attempt == WHEEL_WAIT_ATTEMPTS:
                raise ReleaseError(
                    f"{exc} (after {WHEEL_WAIT_ATTEMPTS} reads"
                    f" {WHEEL_WAIT_INTERVAL_SECONDS} s apart)"
                ) from exc
            print(
                f"PyPI does not serve a wheel for lionagi {version} yet ({exc});"
                f" reading again in {WHEEL_WAIT_INTERVAL_SECONDS} s",
                file=sys.stderr,
            )
            sleep(WHEEL_WAIT_INTERVAL_SECONDS)


def _require_publish_evidence(read: JsonReader, repo: str, tag: str, sha: str) -> None:
    # A release's target_commitish may be a moving branch. The Actions run
    # records the commit that actually ran the wheel upload, even if a tag moves.
    runs = _pages(
        read,
        f"repos/{repo}/actions/workflows/release.yml/runs?event=release&head_sha={sha}",
        "workflow_runs",
    )
    for run in runs:
        if (
            run.get("event") != "release"
            or run.get("head_sha") != sha
            or run.get("head_branch") != tag
            or run.get("path") != ".github/workflows/release.yml"
        ):
            continue
        run_id = run.get("id")
        if not isinstance(run_id, int) or isinstance(run_id, bool):
            raise ReleaseError("release workflow run has no numeric id")
        # A later retry may fail because PyPI already has the wheel. Retain the
        # successful upload from an earlier attempt of that same run.
        jobs = _pages(read, f"repos/{repo}/actions/runs/{run_id}/jobs?filter=all", "jobs")
        for job in jobs:
            if (
                job.get("name") != "deploy"
                or job.get("head_sha") != sha
                or job.get("status") != "completed"
                or job.get("conclusion") != "success"
            ):
                continue
            if any(
                step.get("name") == "Publish package to PyPI"
                and step.get("status") == "completed"
                and step.get("conclusion") == "success"
                for step in job.get("steps", [])
            ):
                return
    raise ReleaseError("no successful release workflow wheel upload binds this tag to its commit")


def resolve(
    env: Mapping[str, str],
    read_github: JsonReader = github_json,
    read_pypi: JsonReader = pypi_json,
    *,
    prepare_image: bool = False,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, str]:
    event = env.get("GITHUB_EVENT_NAME")
    repo = env.get("GITHUB_REPOSITORY", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ReleaseError("invalid GitHub repository")
    if event == "workflow_dispatch":
        branch = env.get("RELEASE_BRANCH")
        if not branch or env.get("GITHUB_REF") != f"refs/heads/{branch}":
            raise ReleaseError("manual image publication must run from the release branch")
        version = env.get("INPUT_VERSION", "")
        tag = f"v{version}"
    elif event == "release":
        tag = env.get("RELEASE_TAG", "")
        version = tag[1:] if tag.startswith("v") else ""
        if env.get("RELEASE_ACTION") != "published" or env.get("GITHUB_REF") != f"refs/tags/{tag}":
            raise ReleaseError("expected a published release at its tag ref")
    else:
        raise ReleaseError("unsupported release event")
    if not _VERSION.fullmatch(version):
        raise ReleaseError(
            "version must be a numeric x.y.z release, optionally with a/b/rc/post/dev suffix"
        )

    release = read_github(f"repos/{repo}/releases/tags/{tag}")
    if (
        release.get("tag_name") != tag
        or release.get("draft") is not False
        or not release.get("published_at")
    ):
        raise ReleaseError("version does not name a published GitHub release")
    if event == "release" and str(release.get("id")) != env.get("RELEASE_ID"):
        raise ReleaseError("published release identity changed")
    sha = read_github(f"repos/{repo}/commits/{tag}").get("sha", "")
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise ReleaseError("release tag does not resolve to a full commit SHA")
    if event == "release" and sha != env.get("GITHUB_SHA"):
        raise ReleaseError("release tag moved away from the event commit")
    if prepare_image and (sha != env.get("RESOLVED_SHA") or version != env.get("RESOLVED_VERSION")):
        raise ReleaseError("release source changed after validation")

    # The checks below narrow by path, so a reader can tell which evidence each
    # caller demands. A release event only needs the tag, the tag's commit and
    # the source metadata; it can run before PyPI has the wheel. An image
    # preparation rechecks the pinned source and version and then waits for PyPI
    # to serve the published wheel. A manual repair (workflow_dispatch) additionally requires
    # the wheel and the release workflow's successful upload history, neither of
    # which a release event can assume exist yet.
    source = read_github(f"repos/{repo}/contents/pyproject.toml?ref={sha}")
    if source.get("encoding") != "base64":
        raise ReleaseError("release source package metadata is unavailable")
    project = tomllib.loads(base64.b64decode(source["content"]).decode())["project"]
    if project.get("name") != "lionagi" or project.get("version") != version:
        raise ReleaseError("release tag and source package version do not match")

    if prepare_image:
        _await_published_wheel(read_pypi, version, sleep)
    elif event == "workflow_dispatch":
        _require_published_wheel(read_pypi, version)
    if event == "workflow_dispatch":
        _require_publish_evidence(read_github, repo, tag, sha)
    result = {"version": version, "sha": sha}
    if prepare_image:
        package = read_pypi("")
        info, releases = package.get("info"), package.get("releases")
        if (
            not isinstance(info, dict)
            or info.get("name") != "lionagi"
            or not isinstance(releases, dict)
        ):
            raise ReleaseError("PyPI did not list the versions of lionagi")
        result["publish_latest"] = str(newest_1x(releases) == version).lower()
    else:
        # Only source resolution feeds the test job's matrix. Image preparation runs after tests.
        result["python_versions"] = json.dumps(release_python_versions(version, event))
    return result


def release_python_versions(version: str, event: str) -> list[str]:
    """Interpreter range for the tagged source. Only manual 0.x runs end at Python 3.13."""
    legacy = int(version.split(".", 1)[0]) == 0
    first_minor = 10 if legacy else 11
    last_minor = 13 if legacy and event != "release" else 14
    return [f"3.{minor}" for minor in range(first_minor, last_minor + 1)]


def main() -> int:
    try:
        if sys.argv[1:] not in ([], ["--prepare-image"]):
            raise ReleaseError("usage: resolve_image_release.py [--prepare-image]")
        values = resolve(os.environ, prepare_image=bool(sys.argv[1:]))
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            for key, value in values.items():
                output.write(f"{key}={value}\n")
        print(f"Validated lionagi {values['version']} at {values['sha']}")
    except ReleaseError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    except (
        KeyError,
        TypeError,
        ValueError,
        OSError,
        subprocess.TimeoutExpired,
    ) as exc:
        # A deliberate refusal is a ReleaseError; anything else here is a bug or
        # an unexpected API shape, and its type is what tells them apart.
        print(f"::error::{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
