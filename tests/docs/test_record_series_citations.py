"""Which series a record number means (ADR-0147 Amendment 1 A7).

Nine of lion1's records are records of this corpus, ADR-0148 to ADR-0155 and ADR-0160, and lion1's
numbers 0001 to 0029 name other records here. A citation has to say which it means.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ADR_DIR = REPO_ROOT / "docs" / "adr"
MIGRATED = (*range(148, 157), 160)  # 156 restates what several others decided for the moved code

# `lion1 ADR-0009` and `lionagi ADR-0011` say which series they mean
_SHARED = re.compile(r"(?<![\w-])(lion1 |lionagi )?ADR-00(0[1-9]|[12][0-9])\b")


def test_no_migrated_record_names_another_by_its_lion1_number() -> None:
    found = []
    for number in MIGRATED:
        (path,) = ADR_DIR.glob(f"ADR-{number:04d}-*.md")
        text = path.read_text(encoding="utf-8")
        found += [
            f"{path.name}: {hit.group(0)}"
            for hit in re.finditer(r"lion1 ADR-00(0[1-8]|10)\b|\[\[", text)
        ]
    assert not found, found


def test_the_runtime_cites_no_record_by_a_number_two_series_share() -> None:
    assert _SHARED.search("(ADR-0004/C1)").group(1) is None
    assert _SHARED.search("(lion1 ADR-0009/C4)").group(1) == "lion1 "
    paths = [
        p
        for root in ("lionagi/runtime", "tests/runtime", "lionagi/backends", "tests/backends")
        for p in sorted((REPO_ROOT / root).rglob("*.py"))
    ]
    assert paths, "no runtime source found"
    found = [
        f"{p.relative_to(REPO_ROOT)}:{i}: {hit.group(0)}"
        for p in paths
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        for hit in _SHARED.finditer(line)
        if hit.group(1) is None
    ]
    assert not found, found
