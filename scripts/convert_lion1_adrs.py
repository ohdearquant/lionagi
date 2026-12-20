"""Convert lion1's design records ADR-0001 to ADR-0008 into docs/adr/ (ADR-0147 Amendment 1 A7).

The runtime moved whole, so its eight records move whole too, renumbered ADR-0148 to ADR-0155.
The conversion below is everything that changes in a record's text:

- the YAML front matter becomes this corpus's header, under the title;
- a reference to a migrated record takes its new number, and a link to one points at its new
  file; a reference to a record that is not migrated reads "lion1 ADR-NNNN" and links nowhere;
- a source path under ``src/lion1/`` is repointed to ``lionagi/runtime/``, and a test path whose
  module moved to ``tests/runtime/`` is repointed there;
- the sections of lion1 ADR-0007 that describe notes are marked removed by ADR-0147 D3, and its
  S2, whose point stands beside a note store, is marked amended;
- the constraint of lion1 ADR-0004 that native tool calling reverses for the backends built for
  it (its C4) is marked amended by ADR-0157 D3;
- lion1 ADR-0001, ADR-0005 and ADR-0006, which name notes in passing, open with a banner saying
  which of their mentions describe lion1's notes;
- a path naming lion1's notes module (``src/lion1/notes.py`` or ``hub/notes.py``) is marked as
  lion1's, since no file of this repository holds it;
- outside a code fence a run of blank lines becomes one, and a fence that opens without a
  language opens as ``text``, as the documentation's markdown lint asks.

``tests/docs/test_lion1_adr_migration.py`` reads each source at ``SOURCE_COMMIT`` and requires
the record in docs/adr/ to equal its conversion.

Usage: ``uv run python scripts/convert_lion1_adrs.py [--check] [--source-dir DIR]``. Without
``--check`` it writes the eight records; with it, it reports each record that differs and exits 1.
The sources are read with git at ``SOURCE_COMMIT``, since lion1/ is no longer in the tree, or from
``--source-dir`` when one is given.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ADR_DIR = REPO_ROOT / "docs" / "adr"
SOURCE_DIR = "lion1/docs/adr"

# A commit whose tree holds lion1/docs/adr/ as this conversion read it; the sources are read there.
SOURCE_COMMIT = "30d3aa88c50c42ada90bf296a725168ab43ac78d"

AMENDMENT = "[ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) Amendment 1 A7"
REMOVED = "[ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) D3"
NATIVE = "[ADR-0157](ADR-0157-backends-and-integrations-on-the-runtime.md) D3"

# The constraint of lion1 ADR-0004 that native tool calling reverses for the backends built for it
# (ADR-0157 D3), as its heading opens in the source.
NATIVE_HEADING = "### C4:"


@dataclass(frozen=True)
class Migrated:
    """One record that moves: where it was in lion1 and what it becomes here."""

    source: str  # path under lion1/docs/adr/
    number: int  # its number in this corpus
    slug: str  # its file name's slug in this corpus
    area: str  # one of this corpus's areas
    implementation: str  # implemented | partial, read from lion1's liveness line

    @property
    def name(self) -> str:
        return f"ADR-{self.number:04d}-{self.slug}.md"


MIGRATED: dict[int, Migrated] = {
    1: Migrated(
        "001-actor/ADR-0001-the-actor.md",
        148,
        "the-actor-and-its-privileges",
        "agent-roles",
        "implemented",
    ),
    2: Migrated("002-run/ADR-0002-the-run.md", 149, "the-run", "orchestration", "partial"),
    3: Migrated("003-bounds/ADR-0003-the-bounds.md", 150, "the-bounds", "orchestration", "partial"),
    4: Migrated(
        "004-language/ADR-0004-the-language.md", 151, "the-language", "utilities", "implemented"
    ),
    5: Migrated(
        "005-handler/ADR-0005-command-handling.md",
        152,
        "command-handling-the-bus-and-hooks",
        "actions-tools",
        "implemented",
    ),
    6: Migrated(
        "006-notification/ADR-0006-the-notification.md",
        153,
        "the-notification",
        "messages-context",
        "partial",
    ),
    7: Migrated(
        "007-record/ADR-0007-the-record.md",
        154,
        "the-record-the-view-and-the-notes",
        "messages-context",
        "partial",
    ),
    8: Migrated("008-program/ADR-0008-the-program.md", 155, "the-program", "utilities", "partial"),
}

# The runtime's source modules: a path under src/lion1/ naming one of them is repointed.
RUNTIME_MODULES = frozenset({"actor", "bus", "checkpoint", "lndl", "record", "runstore", "spec"})

# The test modules the records cite whose tests moved to tests/runtime/. The others the records
# cite (the notes, hooks, backend and bench tests) left with the hub and keep their lion1 paths.
MOVED_TESTS = frozenset(
    {
        "test_actor",
        "test_actor_edges",
        "test_actor_effects",
        "test_actor_execution",
        "test_actor_hooks",
        "test_chat",
        "test_lndl",
        "test_lndl_guidance",
        "test_program",
        "test_spec",
    }
)

# The sections of lion1 ADR-0007 that describe notes, which the runtime no longer keeps
# (ADR-0147 D3): each heading or consequence that opens one, as it reads in the source.
NOTES_HEADINGS = (
    "### C5:",
    "### C7:",
    "### C8:",
    "### D3:",
    "### D4:",
    "### D5:",
    "### D6:",
    "### D7:",
)
NOTES_CONSEQUENCES = ("- **S4**: ", "- **S6**: ")
# A consequence whose point stands but which also names the note store: marked, kept whole.
NOTES_AMENDED = ("- **S2**: ",)

# The records that name notes in passing: a banner under the header says which mentions are lion1's.
NOTES_BANNERS = {
    1: (
        "Where this record names a profile's note store, the note commands among the default"
        " handlers or the actor's note stores, it describes lion1's."
    ),
    5: (
        "Where this record names the note store a handler's `Context` carries, or a note that"
        " `Context.get` reads (S6), it describes lion1's."
    ),
    6: (
        "The `notes written:` line and turn one's `notes kept:` line are lion1's notification;"
        " the runtime writes neither."
    ),
}

_FRONT_KEYS = frozenset({"adr", "status", "liveness", "date", "area", "kind", "depends_on", "tags"})
_STATUS = {"draft": "Proposed"}
_RELATION = {"new": "depends on", "extends": "extends"}

# A wiki link, its pipe escaped as `\|` inside a table row.
_WIKI = re.compile(
    r"\[\[ADR-(?P<n>\d{4})-[A-Za-z0-9-]+(?:#\^[a-z0-9]+)?\\?\|(?P<text>[^\]|\\]+)\]\]"
)
_BARE = re.compile(r"(?<![\w/-])ADR-(?P<n>\d{4})(?![\w])")
_REFERENCE = re.compile(rf"{_WIKI.pattern}|{_BARE.pattern.replace('(?P<n>', '(?P<m>')}")
_SOURCE_PATH = re.compile(r"`src/lion1/(?P<mod>[a-z_]+)\.py`")
_TEST_PATH = re.compile(r"`tests/(?P<mod>test_[a-z_]+)\.py`")
_NOTES_PATH = re.compile(r"(?<!lion1's )`(?:src/lion1|hub)/notes\.py`")


class ConversionError(ValueError):
    """A source that does not have the shape the conversion reads."""


def _lion1_number(token: str) -> int | None:
    """The lion1 record a four-digit number names, or None for a number outside that series."""
    n = int(token)
    return n if 1 <= n <= 29 else None


def _reference(match: re.Match[str]) -> str:
    if match.group("n") is not None:  # a wiki link
        n, text = _lion1_number(match.group("n")), match.group("text")
        if n is None or not text.startswith(f"ADR-{n:04d}"):
            raise ConversionError(f"a link this conversion does not read: {match.group(0)!r}")
        rest = text[len(f"ADR-{n:04d}") :]
        if n in MIGRATED:
            m = MIGRATED[n]
            return f"[ADR-{m.number:04d}{rest}]({m.name})"
        return f"lion1 ADR-{n:04d}{rest}"
    n = _lion1_number(match.group("m"))
    if n is None:  # a record of this corpus, named as such ("lionagi ADR-0147")
        return match.group(0)
    if n in MIGRATED:
        return f"ADR-{MIGRATED[n].number:04d}"
    return f"lion1 ADR-{n:04d}"


def _references(text: str) -> str:
    return _REFERENCE.sub(_reference, text)


def _paths(text: str) -> str:
    def source(m: re.Match[str]) -> str:
        mod = m.group("mod")
        return f"`lionagi/runtime/{mod}.py`" if mod in RUNTIME_MODULES else m.group(0)

    text = _NOTES_PATH.sub(lambda m: f"lion1's {m.group(0)}", text)

    def test(m: re.Match[str]) -> str:
        mod = m.group("mod")
        return f"`tests/runtime/{mod}.py`" if mod in MOVED_TESTS else m.group(0)

    return _TEST_PATH.sub(test, _SOURCE_PATH.sub(source, text))


def _front_matter(text: str) -> tuple[dict[str, object], str]:
    """The front matter's fields and the text after it."""
    if not text.startswith("---\n"):
        raise ConversionError("no front matter")
    end = text.find("\n---\n", 3)
    if end < 0:
        raise ConversionError("front matter is not closed")
    fields: dict[str, object] = {}
    key: str | None = None
    for line in text[4:end].split("\n"):
        if not line.strip():
            continue
        if line.startswith("  - "):
            if key is None or not isinstance(fields[key], list):
                raise ConversionError(f"a list item outside a list: {line!r}")
            fields[key].append(line[4:].strip().strip('"'))
            continue
        key, sep, value = line.partition(":")
        if not sep or key not in _FRONT_KEYS or key in fields:
            raise ConversionError(f"a front matter line this conversion does not read: {line!r}")
        value = value.strip()
        fields[key] = [] if value in ("", "[]") else value.strip('"')
    missing = _FRONT_KEYS - {"tags"} - fields.keys()
    if missing:
        raise ConversionError(f"front matter lacks {', '.join(sorted(missing))}")
    return fields, text[end + len("\n---\n") :]


def _header(m: Migrated, n: int, fields: dict[str, object]) -> str:
    status = _STATUS.get(str(fields["status"]))
    relation = _RELATION.get(str(fields["kind"]))
    liveness = str(fields["liveness"])
    if status is None or relation is None or not liveness.startswith("operating"):
        raise ConversionError(f"lion1 ADR-{n:04d}: a status, kind or liveness without a mapping")
    if fields["adr"] != f"ADR-{n:04d}":
        raise ConversionError(f"lion1 ADR-{n:04d}: its front matter names {fields['adr']}")
    depends = [
        _references(f"[[{d}]]" if not d.startswith("[[") else d) for d in fields["depends_on"]
    ]
    relations = f"migrated whole from lion1's record {n:04d} by {AMENDMENT}"
    if depends:
        relations += f"; {relation} {', '.join(depends)}"
    lines = [
        f"- **Status**: {status}",
        "- **Kind**: Retrospective",
        f"- **Implementation-status**: {m.implementation}; lion1 recorded it as "
        f"{_references(liveness)}",
        f"- **Area**: {m.area}",
        f"- **Date**: {fields['date']}",
        f"- **Relations**: {relations}",
    ]
    return "\n".join(lines)


def _mark_notes(body: str) -> str:
    lines = body.split("\n")
    out: list[str] = []
    seen: set[str] = set()
    for line in lines:
        heading = next((h for h in NOTES_HEADINGS if line.startswith(h)), None)
        bullet = next((c for c in NOTES_CONSEQUENCES if line.startswith(c)), None)
        amended = next((c for c in NOTES_AMENDED if line.startswith(c)), None)
        if heading is not None:
            seen.add(heading)
            out += [
                line,
                "",
                f"> **Removed by {REMOVED}.** The runtime keeps no notes; this section",
            ]
            out.append("> describes lion1's.")
        elif bullet is not None:
            seen.add(bullet)
            out.append(f"{bullet}_Removed by {REMOVED}._ {line[len(bullet) :]}")
        elif amended is not None:
            seen.add(amended)
            out.append(
                f"{amended}_Amended by {REMOVED}: no run keeps a note store, so where this"
                " item says a run keeps only its note store, it keeps only its record._ "
                f"{line[len(amended) :]}"
            )
        else:
            out.append(line)
    absent = set(NOTES_HEADINGS + NOTES_CONSEQUENCES + NOTES_AMENDED) - seen
    if absent:
        raise ConversionError(f"lion1 ADR-0007 lacks {', '.join(sorted(absent))}")
    return "\n".join(out)


def _mark_native(body: str) -> str:
    lines = body.split("\n")
    at = [i for i, line in enumerate(lines) if line.startswith(NATIVE_HEADING)]
    if len(at) != 1:
        raise ConversionError(f"lion1 ADR-0004 holds {len(at)} headings opening {NATIVE_HEADING}")
    mark = [
        "",
        f"> **Amended by {NATIVE}.** A backend built for native calling sends the specs of the",
        "> profile it serves as the provider's tool schemas, and rebuilds a native call beside text",
        "> as the text followed by the call. For every other backend this constraint holds unchanged.",
    ]
    return "\n".join(lines[: at[0] + 1] + mark + lines[at[0] + 1 :])


def _tidy(text: str) -> str:
    """`text` with one blank line where it had several, outside code fences, and ``text`` on
    every fence that opens without a language; a fence's contents are left as they are."""
    out: list[str] = []
    fenced = False
    for line in text.split("\n"):
        if line.lstrip().startswith("```"):
            if not fenced and line.strip() == "```":
                line = line.replace("```", "```text", 1)
            fenced = not fenced
        elif not fenced and not line.strip() and out and not out[-1].strip():
            continue
        out.append(line)
    return "\n".join(out)


def convert(n: int, source: str) -> str:
    """lion1 record ``n``'s text as this corpus holds it."""
    m = MIGRATED[n]
    fields, rest = _front_matter(source)
    body = rest.lstrip("\n")
    title, newline, after = body.partition("\n")
    if not title.startswith(f"# ADR-{n:04d}: ") or not newline:
        raise ConversionError(
            f"lion1 ADR-{n:04d}: the title is not the first line after the front matter"
        )
    if n == 7:
        after = _mark_notes(after)
    if n == 4:
        after = _mark_native(after)
    converted = _paths(_references(f"{title}\n{after}"))
    if "[[" in converted:
        line = next(x for x in converted.split("\n") if "[[" in x)
        raise ConversionError(f"lion1 ADR-{n:04d}: a link this conversion does not read: {line!r}")
    title, _, after = converted.partition("\n")
    banner = ""
    if n in NOTES_BANNERS:
        banner = (
            f"\n\n> **Superseded in part by {REMOVED}.** The runtime keeps no notes; a host offers"
            f" them as a tool. {NOTES_BANNERS[n]}\n"
        )
    return _tidy(f"{title}\n\n{_header(m, n, fields)}{banner}\n{after}")


def source_at_commit(m: Migrated) -> str:
    """`m`'s lion1 source as ``SOURCE_COMMIT`` holds it, read with git."""
    path = f"{SOURCE_COMMIT}:{SOURCE_DIR}/{m.source}"
    try:
        done = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "cat-file", "blob", path],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except OSError as e:
        raise ConversionError(f"{path}: git could not run ({e}); give --source-dir") from None
    if done.returncode != 0:
        raise ConversionError(f"{path}: {done.stderr.strip() or 'git could not read it'}")
    return done.stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--check", action="store_true", help="report differences, write nothing")
    parser.add_argument("--source-dir", help="read the sources here instead of at SOURCE_COMMIT")
    args = parser.parse_args(argv)
    differ = 0
    for n, m in MIGRATED.items():
        if args.source_dir is None:
            source = source_at_commit(m)
        else:
            source = (Path(args.source_dir) / m.source).read_text(encoding="utf-8")
        text = convert(n, source)
        target = ADR_DIR / m.name
        if args.check:
            held = target.read_text(encoding="utf-8") if target.exists() else None
            if held != text:
                differ += 1
                print(f"{m.name}: differs from lion1 ADR-{n:04d} converted", file=sys.stderr)
        else:
            target.write_text(text, encoding="utf-8")
    return 1 if differ else 0


if __name__ == "__main__":
    sys.exit(main())
