"""Structure of the per-release notes in docs/releases.

The standard is docs/governance/standards/release-notes.md. These checks read
structure only: that the version being released has notes, and that each notes
file has the title block, a changelog with pull request links, bold-led bullets
and no hard-wrapped bullets.
"""

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RELEASES = ROOT / "docs" / "releases"
# Releases before this one were published without a notes file.
FIRST_VERSION_WITH_NOTES = (1, 1, 0)
PULL_LINK = re.compile(r"\(\[#\d+\]\(https://github\.com/ohdearquant/lionagi/pull/\d+\)")
NOTES = sorted(RELEASES.glob("v*.md"))


def _version_tuple(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text)[:3])


def _package_version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        return tomllib.load(handle)["project"]["version"]


def _in_development() -> str | None:
    """The version that is being written, 2.0.0 while the package is 2.0.0.dev0, or None for a release."""
    version, dev, _ = _package_version().partition(".dev")
    return version if dev else None


def _blocks(lines: list[str]) -> list[list[str]]:
    """Runs of non-blank lines, with fenced code and headings left out."""
    blocks: list[list[str]] = []
    current: list[str] = []
    fenced = False
    for line in lines:
        if line.startswith("```"):
            fenced = not fenced
            continue
        if fenced or line.startswith("#"):
            continue
        if line.startswith("- ") and current:
            blocks.append(current)
            current = []
        if line.strip():
            current.append(line)
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    return blocks


def _section(lines: list[str], heading_prefix: str) -> list[str]:
    start = next(
        (index for index, line in enumerate(lines) if line.startswith(heading_prefix)),
        None,
    )
    if start is None:
        return []
    end = next(
        (index for index in range(start + 1, len(lines)) if lines[index].startswith("## ")),
        len(lines),
    )
    return lines[start + 1 : end]


def test_the_package_version_has_release_notes():
    version = _in_development() or _package_version()
    if _version_tuple(version) < FIRST_VERSION_WITH_NOTES:
        pytest.skip("released before notes files existed")
    assert (RELEASES / f"v{version}.md").is_file(), (
        f"docs/releases/v{version}.md is missing: the pull request that sets "
        "the version adds the release notes "
        "(docs/governance/standards/release-notes.md)"
    )


def test_the_notes_glob_found_the_first_notes_file():
    # An empty glob would make every parametrized check below pass on nothing.
    assert RELEASES / "v1.1.0.md" in NOTES


@pytest.mark.parametrize("path", NOTES, ids=lambda path: path.name)
def test_release_notes_follow_the_standard(path: Path):
    version = path.stem[1:]
    lines = path.read_text(encoding="utf-8").split("\n")

    assert lines[0] == f"# lionagi v{version}"
    date = "not released yet" if version == _in_development() else r"\d{4}-\d{2}-\d{2}"
    assert any(re.fullmatch(rf"\*\*Date\*\*: {date}", line) for line in lines[:6])
    assert any(re.fullmatch(r"\*\*Previous\*\*: v\d+\.\d+\.\d+", line) for line in lines[:6])

    changelog = _section(lines, "## Changelog")
    assert changelog, "no '## Changelog' section"
    upgrading = _section(lines, "## Upgrading")

    for block in _blocks(upgrading) + _blocks(changelog):
        first = block[0]
        if first.startswith("- "):
            assert first.startswith("- **"), f"bullet without a bold lead: {first[:80]}"
            assert len(block) == 1, f"bullet continued on a second line: {first[:80]}"

    for block in _blocks(changelog):
        text = " ".join(block)
        if text.startswith("**Full changelog**"):
            continue
        assert PULL_LINK.search(text), f"no pull request link: {text[:80]}"
