"""A record of 2.0 names tests that are in this repository.

The records from ADR-0147 on point at the tests that pin what they state. Several came from lion1 with
their text, and a section that still describes lion1 says so (`describes lion1's`) and may name its tests.
"""

import re
from pathlib import Path

ROOT = Path(__file__).parents[2]
FIRST = 147  # the older records are of 1.x, whose tests are on its branch
_NAMED = re.compile(r"\btest_[a-z0-9_]+\b")
_LION1 = "describes lion1's"


def _defined() -> set[str]:
    """The name of every test, and of every file of tests."""
    names = set()
    for path in (ROOT / "tests").rglob("*.py"):
        names.add(path.stem)
        names.update(re.findall(r"\bdef (test_\w+)", path.read_text(encoding="utf-8")))
    return names


def _absent(text: str, defined: set[str]) -> list[str]:
    """The tests a record names and nothing defines, but for its sections that describe lion1."""
    sections = re.split(r"^(?=#{2,3} )", text, flags=re.MULTILINE)
    return [
        name
        for section in sections
        if _LION1 not in " ".join(section.replace("\n>", "\n").split())
        for name in _NAMED.findall(section)
        if name not in defined
    ]


def test_every_test_a_record_names_is_here():
    defined = _defined()
    records = [
        p
        for p in sorted((ROOT / "docs/adr").glob("ADR-*.md"))
        if int(p.name.split("-")[1]) >= FIRST
    ]
    assert len(records) >= 20
    assert sum(len(_NAMED.findall(p.read_text(encoding="utf-8"))) for p in records) > 200
    absent = {p.name: _absent(p.read_text(encoding="utf-8"), defined) for p in records}
    assert {name: tests for name, tests in absent.items() if tests} == {}


def test_a_name_nothing_defines_is_found_outside_a_section_that_describes_lion1():
    text = (
        "# R\n\n### C1\n\n`test_here` and\n`test_gone` pin it.\n\n"
        "### C2\n\n> The runtime keeps none; this section\n> describes lion1's.\n\n`test_of_lion1`\n\n"
        "### C3\n\n`tests/test_no_file.py`\n"
    )
    assert _absent(text, {"test_here"}) == ["test_gone", "test_no_file"]
