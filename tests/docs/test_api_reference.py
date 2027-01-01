# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Each name the reference pages ask for is one the package has: the site is built without a word about one it has not."""

import re
from pathlib import Path
from pkgutil import resolve_name

import pytest

DOCS = Path(__file__).parents[2] / "docs"
_ENTRY = re.compile(r"^::: (?P<name>\S+)\n(?P<options>(?: +.*\n?)*)", re.M)
_MEMBER = re.compile(r"^ +- \"?(\w+)\"?$", re.M)


def _entries():
    for page in sorted(DOCS.rglob("*.md")):
        for entry in _ENTRY.finditer(page.read_text(encoding="utf-8")):
            yield entry["name"], _MEMBER.findall(entry["options"])


ENTRIES = list(_entries())


def test_the_pages_are_read():
    assert "lionagi.Session" in dict(ENTRIES) and "flow" in dict(ENTRIES)["lionagi.Session"]


@pytest.mark.parametrize(("name", "members"), ENTRIES, ids=[name for name, _ in ENTRIES])
def test_what_a_page_lists_is_there(name, members):
    found = resolve_name(name)
    assert [one for one in members if not hasattr(found, one)] == []
