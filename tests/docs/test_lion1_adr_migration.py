"""lion1's design records in this corpus (ADR-0147 Amendment 1 A7).

lion1 ADR-0001 to ADR-0008 moved whole into docs/adr/ as ADR-0148 to ADR-0155, converted by
``scripts/convert_lion1_adrs.py`` and by nothing else: each record here equals its source, read at
the commit the script names, after that conversion. Five more lion1 records wait for later steps
in ``docs/lion1-adr/``, a holding folder that takes no other file.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from scripts.convert_lion1_adrs import (
    MIGRATED,
    SOURCE_COMMIT,
    SOURCE_DIR,
    ConversionError,
    convert,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ADR_DIR = REPO_ROOT / "docs" / "adr"
HOLDING_DIR = REPO_ROOT / "docs" / "lion1-adr"

# Kept unchanged until their step lands: four for step 3 (backends, the box and the coding tools,
# the web tools, the Messages backend) and delegation for step 5.
HELD = frozenset(
    {
        "ADR-0009-backends.md",
        "ADR-0010-delegation.md",
        "ADR-0011-the-box.md",
        "ADR-0023-the-web-tools.md",
        "ADR-0028-the-messages-backend-and-the-api-key-accounts.md",
    }
)


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


@pytest.fixture(scope="module")
def sources() -> dict[int, str]:
    """Each migrated record's lion1 source, read at SOURCE_COMMIT."""
    try:
        if _git("rev-parse", "--git-dir").returncode != 0:
            pytest.skip("not a git checkout")
    except OSError:
        pytest.skip("git is not available")
    if _git("rev-parse", "--is-shallow-repository").stdout.strip() == "true":
        pytest.skip("a shallow checkout does not hold the commit the sources are read at")
    found: dict[int, str] = {}
    for n, m in MIGRATED.items():
        done = _git("cat-file", "blob", f"{SOURCE_COMMIT}:{SOURCE_DIR}/{m.source}")
        assert done.returncode == 0, f"{SOURCE_DIR}/{m.source} at {SOURCE_COMMIT}: {done.stderr}"
        found[n] = done.stdout
    return found


@pytest.mark.parametrize("n", sorted(MIGRATED))
def test_each_migrated_record_is_its_source_after_the_conversion(
    n: int, sources: dict[int, str]
) -> None:
    held = (ADR_DIR / MIGRATED[n].name).read_text(encoding="utf-8")
    assert held == convert(n, sources[n])


# The record that restates what lion1's 0018, 0019, 0025 and 0026 decided for the moved code.
RESTATED = "ADR-0156-the-chat-loop-the-restore-and-the-flow-driver.md"

# A number this repository reuses, as the moved code and its tests could still cite it: lion1's
# 0001 to 0029. One cited as `lion1 ADR-0009`, or as `lionagi ADR-0011`, says which series it means.
_SERIES_NUMBER = re.compile(r"(?<![\w-])(lion1 |lionagi )?ADR-00(0[1-9]|[12][0-9])\b")


def test_no_migrated_record_names_another_by_its_lion1_number() -> None:
    names = [m.name for m in MIGRATED.values()] + [RESTATED]
    texts = {name: (ADR_DIR / name).read_text(encoding="utf-8") for name in names}
    found = [
        f"{name}: {hit.group(0)}"
        for name, text in texts.items()
        for hit in re.finditer(r"lion1 ADR-000[1-8]\b|\[\[", text)
    ]
    assert not found, found


def test_the_runtime_cites_no_record_by_a_number_two_series_share() -> None:
    assert _SERIES_NUMBER.search("(ADR-0004/C1)").group(1) is None
    assert _SERIES_NUMBER.search("(lion1 ADR-0009/C4)").group(1) == "lion1 "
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
        for hit in _SERIES_NUMBER.finditer(line)
        if hit.group(1) is None
    ]
    assert not found, found


# Code and configuration name no path under lion1/: a hook or a filter pointed at a removed path
# passes by matching nothing. Two files read lion1's records at the commit that held them, and name
# that path by design.
_CODE_AND_CONFIG = ("lionagi", "lionhub", "apps", "tests", "scripts", ".github/workflows")
_CONFIG_FILES = ("pyproject.toml", ".pre-commit-config.yaml")
_READ_AT_A_COMMIT = frozenset(
    {"scripts/convert_lion1_adrs.py", "tests/docs/test_lion1_adr_migration.py"}
)
_NOT_SOURCE = frozenset(
    {"node_modules", ".venv", "__pycache__", "dist", "build", "target", ".pytest_cache"}
)
_LION1_PATH = re.compile(r"(?<![\w.-])lion1/")


def test_no_code_or_configuration_names_a_path_under_lion1() -> None:
    assert _LION1_PATH.search("cache-dependency-glob: lion1/uv.lock")
    assert _LION1_PATH.search("`src/lion1/actor.py`")
    assert not _LION1_PATH.search("docs/lion1-adr/ADR-0009-backends.md")
    paths = [
        p
        for root in _CODE_AND_CONFIG
        for p in sorted((REPO_ROOT / root).rglob("*"))
        if p.is_file() and not _NOT_SOURCE.intersection(p.relative_to(REPO_ROOT).parts)
    ]
    paths += [REPO_ROOT / name for name in _CONFIG_FILES]
    assert len(paths) > 100, f"{len(paths)} files read: the scan is not reading the tree"
    found = []
    for p in paths:
        rel = p.relative_to(REPO_ROOT).as_posix()
        if rel in _READ_AT_A_COMMIT:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # a binary file names no path
        found += [
            f"{rel}:{i}" for i, line in enumerate(text.splitlines(), 1) if _LION1_PATH.search(line)
        ]
    assert not found, "\n".join(found)


def test_the_holding_folder_holds_exactly_the_records_later_steps_draw_on() -> None:
    held = {p.name for p in HOLDING_DIR.iterdir()}
    assert held == HELD


# The conversion itself, on small sources that each carry one shape.


def _source(body: str, *, adr: str = "ADR-0002", kind: str = "new", extra: str = "") -> str:
    return (
        f"---\nadr: {adr}\nstatus: draft\nliveness: operating (landed with ADR-0003)\n\n"
        f'date: "2026-09-23"\narea: run\nkind: {kind}\ndepends_on:\n'
        f'  - "[[ADR-0001-the-actor|ADR-0001]]"\n{extra}tags:\n  - adr\n---\n\n'
        f"# {adr}: The run\n\n{body}\n"
    )


def test_the_front_matter_becomes_the_header_under_the_title() -> None:
    out = convert(2, _source("Body."))
    assert out.split("\n")[:9] == [
        "# ADR-0149: The run",
        "",
        "- **Status**: Proposed",
        "- **Kind**: Retrospective",
        "- **Implementation-status**: partial; lion1 recorded it as operating (landed with "
        "ADR-0150)",
        "- **Area**: orchestration",
        "- **Date**: 2026-09-23",
        "- **Relations**: migrated whole from lion1's record 0002 by "
        "[ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) Amendment 1 A7; depends on "
        "[ADR-0148](ADR-0148-the-actor-and-its-privileges.md)",
        "",
    ]
    assert out.endswith("\nBody.\n")


def test_an_extending_record_says_it_extends() -> None:
    assert "; extends [ADR-0148]" in convert(2, _source("Body.", kind="extends"))


@pytest.mark.parametrize(
    ("written", "converted"),
    [
        ("[[ADR-0003-the-bounds|ADR-0003]]", "[ADR-0150](ADR-0150-the-bounds.md)"),
        ("[[ADR-0008-the-program#^d3|ADR-0008/D3]]", "[ADR-0155/D3](ADR-0155-the-program.md)"),
        (
            "| [[ADR-0008-the-program#^d1\\|ADR-0008/D1]] |",
            "| [ADR-0155/D1](ADR-0155-the-program.md) |",
        ),
        ("[[ADR-0009-backends#^c6|ADR-0009/C6]]", "lion1 ADR-0009/C6"),
        ("(ADR-0003)", "(ADR-0150)"),
        ("ADR-0025 D6", "lion1 ADR-0025 D6"),
        ("lionagi ADR-0147 D3", "lionagi ADR-0147 D3"),
        ("`src/lion1/actor.py`", "`lionagi/runtime/actor.py`"),
        ("`src/lion1/notes.py`", "lion1's `src/lion1/notes.py`"),
        ("`tests/test_actor.py`", "`tests/runtime/test_actor.py`"),
        ("`tests/test_notes.py`", "`tests/test_notes.py`"),
    ],
)
def test_a_reference_or_a_path_converts_as_the_amendment_says(written: str, converted: str) -> None:
    assert convert(2, _source(written)).endswith(f"\n{converted}\n")


@pytest.mark.parametrize(
    "source",
    [
        _source("Body.", extra="owner: someone\n"),
        _source("Body.", adr="ADR-0003"),
        _source("Body.").replace("# ADR-0002: The run", "Text first.\n\n# ADR-0002: The run"),
        _source("[[ADR-0002-the-run]]"),
        _source("Body.").replace("status: draft", "status: accepted"),
        "# ADR-0002: The run\n",
    ],
    ids=[
        "unknown-key",
        "other-number",
        "title-not-first",
        "unread-link",
        "unmapped-status",
        "no-front-matter",
    ],
)
def test_a_source_the_conversion_does_not_read_is_refused(source: str) -> None:
    with pytest.raises(ConversionError):
        convert(2, source)


@pytest.mark.parametrize(
    ("n", "names"),
    [
        (1, "the note commands among the default handlers or the actor's note stores"),
        (5, "or a note that `Context.get` reads (S6), it describes lion1's."),
        (6, "turn one's `notes kept:` line are lion1's notification; the runtime writes neither."),
    ],
)
def test_a_record_that_names_notes_in_passing_opens_with_a_banner_under_its_header(
    n: int, names: str
) -> None:
    banner = "> **Superseded in part by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3.**"
    out = convert(n, _source("Body.", adr=f"ADR-{n:04d}"))
    assert out.count(banner) == 1
    head, _, body = out.partition(banner)
    assert "- **Relations**:" in head and "Body." in body
    assert names in body.partition("Body.")[0]
    assert banner not in convert(2, _source("Body."))


def test_a_path_naming_lion1s_notes_module_is_marked_as_lion1s() -> None:
    out = convert(
        2, _source("See `src/lion1/notes.py`, `hub/notes.py` and lion1's `hub/notes.py`.")
    )
    assert (
        "See lion1's `src/lion1/notes.py`, lion1's `hub/notes.py` and lion1's `hub/notes.py`."
        in out
    )


def test_the_notes_sections_of_the_record_are_marked_removed() -> None:
    sections = "\n\n".join(
        [
            *(f"{h} heading\n\nText." for h in ("### C5:", "### C7:", "### C8:")),
            *(
                f"{h} heading\n\nText."
                for h in ("### D3:", "### D4:", "### D5:", "### D6:", "### D7:")
            ),
            "- **S2**: A checkpoint.\n- **S4**: A note.\n- **S6**: Another.",
        ]
    )
    source = _source(sections, adr="ADR-0007").replace(
        "# ADR-0007: The run", "# ADR-0007: The record"
    )
    out = convert(7, source)
    assert (
        out.count("> **Removed by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3.**") == 8
    )
    assert (
        "- **S4**: _Removed by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3._ A note."
        in out
    )
    assert (
        "- **S2**: _Amended by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3: no run"
        " keeps a note store, so where this item says a run keeps only its note store, it keeps"
        " only its record._ A checkpoint." in out
    )
    with pytest.raises(ConversionError, match="lacks ### D7:"):
        convert(7, source.replace("### D7:", "### D9:"))
    with pytest.raises(ConversionError, match=r"lacks - \*\*S2\*\*"):
        convert(7, source.replace("- **S2**: ", "- **S9**: "))


def test_the_constraint_native_calling_reverses_is_marked_amended_under_its_heading() -> None:
    mark = "> **Amended by [ADR-0157](ADR-0157-backends-and-integrations-on-the-runtime.md) D3.**"
    body = (
        "### C3: Before\n\nText.\n\n### C4: Native calls ^c4\n\nNo backend forwards a tool schema."
    )
    out = convert(4, _source(body, adr="ADR-0004"))
    assert out.count(mark) == 1
    heading, _, rest = out.partition("### C4: Native calls ^c4\n\n")
    assert "### C3: Before" in heading and rest.startswith(mark)
    assert "holds unchanged.\n\nNo backend forwards a tool schema." in rest
    assert mark not in convert(2, _source(body))
    for wrong in (body.replace("### C4:", "### C9:"), f"{body}\n\n### C4: Again"):
        with pytest.raises(ConversionError, match=r"headings opening ### C4:"):
            convert(4, _source(wrong, adr="ADR-0004"))
