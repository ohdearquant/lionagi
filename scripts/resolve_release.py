"""Require that a published release names the source the release workflow tests and uploads."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

JsonReader = Callable[[str], dict[str, Any]]
_VERSION = re.compile(
    r"[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?"
)
_SHA = re.compile(r"[0-9a-f]{40}")


class ReleaseError(ValueError):
    """The release does not name a verified source."""


def github_json(path: str) -> dict[str, Any]:
    command = ["gh", "api", path]
    result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "no output"
        raise ReleaseError(
            f"release metadata request failed: gh exited {result.returncode}: {detail}"
        )
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise ReleaseError("release metadata is not an object")
    return value


def resolve(env: Mapping[str, str], read: JsonReader = github_json) -> dict[str, str]:
    """The version and the commit of the release of this event, once they agree with the source."""
    repo = env.get("GITHUB_REPOSITORY", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ReleaseError("invalid GitHub repository")
    tag = env.get("RELEASE_TAG", "")
    if (
        env.get("GITHUB_EVENT_NAME") != "release"
        or env.get("RELEASE_ACTION") != "published"
        or env.get("GITHUB_REF") != f"refs/tags/{tag}"
    ):
        raise ReleaseError("expected a published release at its tag ref")
    version = tag[1:] if tag.startswith("v") else ""
    if not _VERSION.fullmatch(version):
        raise ReleaseError(
            "version must be a numeric x.y.z release, optionally with a/b/rc/post/dev suffix"
        )

    release = read(f"repos/{repo}/releases/tags/{tag}")
    if (
        release.get("tag_name") != tag
        or release.get("draft") is not False
        or not release.get("published_at")
    ):
        raise ReleaseError("version does not name a published GitHub release")
    if str(release.get("id")) != env.get("RELEASE_ID"):
        raise ReleaseError("published release identity changed")
    sha = read(f"repos/{repo}/commits/{tag}").get("sha", "")
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise ReleaseError("release tag does not resolve to a full commit SHA")
    if sha != env.get("GITHUB_SHA"):
        raise ReleaseError("release tag moved away from the event commit")

    source = read(f"repos/{repo}/contents/pyproject.toml?ref={sha}")
    if source.get("encoding") != "base64":
        raise ReleaseError("release source package metadata is unavailable")
    project = tomllib.loads(base64.b64decode(source["content"]).decode())["project"]
    if project.get("name") != "lionagi" or project.get("version") != version:
        raise ReleaseError("release tag and source package version do not match")
    return {"version": version, "sha": sha}


def main() -> int:
    try:
        values = resolve(os.environ)
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            for key, value in values.items():
                output.write(f"{key}={value}\n")
        print(f"Validated lionagi {values['version']} at {values['sha']}")
    except ReleaseError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    except (KeyError, TypeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        # A deliberate refusal is a ReleaseError; anything else here is a bug or
        # an unexpected API shape, and its type is what tells them apart.
        print(f"::error::{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
