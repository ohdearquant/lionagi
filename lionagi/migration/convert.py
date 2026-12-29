# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Convert stored lionagi 1.x references to the names lionagi 2.0.0 uses.

lionagi 2.0.0 removes the old import paths of the modules that moved out of ``lionagi``, so data
that names a class or a callable by an old path stops loading. This module rewrites those names
in copies of the files it is given, from a fixed mapping published with lionagi 1.5.0
(``mapping-2.0.0.json`` beside this file).

It imports only the standard library, but for PyYAML when it reads a YAML file, and never
imports or runs a name it reads, so it runs
under lionagi 1.x, under lionagi 2.0, or as this file on its own::

    python -m lionagi.migration convert --output-dir converted/ session.json
    python convert.py convert --output-dir converted/ session.json

What is rewritten, per format:

``element-json`` (``.json``) and ``element-jsonl`` (``.jsonl``, one document per line)
    The output of ``Element.to_dict`` / ``to_json`` at any nesting: the ``lion_class`` of every
    ``metadata`` object, or ``node_metadata`` as ``to_dict(mode="db")`` names it, and the
    ``item_type`` class list of a ``Pile`` that lionagi 1.x serialized (an object with such a ``lion_class``,
    ``collections`` and ``item_type``). Every other value, message text and ids included, is
    left as it is.

``settings-yaml`` (``.yaml``, ``.yml``)
    A ``.lionagi/settings.yaml`` file or a plugin's ``plugin.yaml``, written as TOML, which is
    what lionagi 2.0 reads: ``settings.yaml`` becomes ``settings.toml``. Every
    ``module:callable`` reference of a settings file that the mapping names is rewritten, which covers the ``hooks:``
    entries and a ``notify.on_terminal`` python adapter ``ref``. A manifest names files of its own
    folder and is trusted by its values, so nothing in it is rewritten. The values are those
    lionagi 1.x reads; the comments are not carried over. A key without a value is left out, since
    TOML has no null, and the record names it under ``left_out``. Two keys are written otherwise:
    an ``enabled`` of a plugin without a value is written as ``false``, which is how lionagi 1.x
    reads it, and named under ``changed``; a record of a trusted plugin that holds a key without a
    value is left out whole, so lionagi 2 asks to trust that plugin again. A key given twice in one
    mapping, merged mappings included, aliases and merges that stand for more values than the file
    has characters, and a whole number beyond 64 bits are refused. Reading YAML needs PyYAML, which lionagi 1.x installs.

A name is rewritten by an exact symbol row first, then by the longest module row that ends at
the name or at a dot, keeping the rest of the name. Originals are never changed: each file is
written to the output directory under its own name: a JSON file only after its converted form
converts again with no further change, a YAML file only after its TOML text reads back as the
same values. Beside each copy a record, ``<name>.migration.json``, names the
converter version, the mapping and its digest, the digests of both files and every rewrite. Each
is created with the original's read, write and execute bits and none it lacks. A file in an
unsupported format, with a JSON object that repeats a key, with text that UTF-8 cannot hold,
nested too deeply to read, or with a malformed name in one of those fields, is reported and not
written.

A state store is not converted here: ``li state report-old-names`` of lionagi 1.x lists the old
names one holds, without changing it.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import tomllib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

__all__ = (
    "CONVERTER_VERSION",
    "FORMATS",
    "MAPPING_SHA256",
    "RECORD_SUFFIX",
    "FileReport",
    "Mapping",
    "MappingError",
    "Rewrite",
    "convert_document",
    "convert_file",
    "convert_files",
    "convert_settings_text",
    "main",
    "toml_text",
)

# Raised whenever what the converter writes for the same input changes.
CONVERTER_VERSION = 3
MAPPING_FILE = "mapping-2.0.0.json"
# The digest of the mapping published with this converter, over the file's bytes.
MAPPING_SHA256 = "28f76b39ed537e2a8d015cfe35c19f97e7f450220e618684ca5222ac7ed590f4"
FORMAT_VERSION = 1
FORMATS = ("element-json", "element-jsonl", "settings-yaml")
RECORD_SUFFIX = ".migration.json"
_SUFFIX_FORMATS = {
    ".json": "element-json",
    ".jsonl": "element-jsonl",
    ".yaml": "settings-yaml",
    ".yml": "settings-yaml",
}
_DOTTED = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")
_ROW_FIELDS = ("old", "new", "deprecated_in", "removed_in")
# A module:callable reference standing on its own: not part of a longer word, path or URL.
_REFERENCE = re.compile(
    r"(?<![A-Za-z0-9_.:/\\-])"
    r"(?P<module>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)"
    r":(?P<attr>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?![A-Za-z0-9_.:])"
)
# A quote opens a quoted YAML scalar only where a token can start.
_SCALAR_STARTS = " \t[{,:"


class MappingError(ValueError):
    """The mapping file is missing, altered or not a mapping this converter reads."""


@dataclass(frozen=True)
class Rewrite:
    """One name rewritten in one file: where, the old name and the new one."""

    pointer: str
    old: str
    new: str


@dataclass
class FileReport:
    """The outcome for one input file."""

    path: str
    format: str | None
    status: str  # "converted", "unchanged" or "refused"
    output: str | None = None
    record: str | None = None
    rewrites: list[Rewrite] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)  # keys of a YAML file that had no value
    changed: list[str] = field(default_factory=list)  # keys of a YAML file given another value

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "format": self.format,
            "status": self.status,
            "output": self.output,
            "record": self.record,
            "rewrites": [vars(r) for r in self.rewrites],
            "problems": list(self.problems),
            "left_out": list(self.left_out),
            "changed": list(self.changed),
        }


class Mapping:
    """The old-to-new names lionagi 2.0.0 needs, read from a published mapping file."""

    def __init__(self, document: dict[str, Any], *, digest: str, name: str = MAPPING_FILE) -> None:
        _validate_document(document)
        self.digest = digest
        self.name = name
        self.source_release: str = document["source_release"]
        self.target_release: str = document["target_release"]
        self._symbols = {row["old"]: row["new"] for row in document["symbols"]}
        self._modules = {row["old"]: row["new"] for row in document["modules"]}
        # Longest first, so the first match is the longest one.
        self._module_order = sorted(self._modules, key=len, reverse=True)
        for new in (*self._symbols.values(), *self._modules.values()):
            if self.rewrite(new) is not None:
                raise MappingError(f"mapping rewrites its own target {new!r} again")

    @classmethod
    def load(
        cls, path: str | os.PathLike[str] | None = None, *, sha256: str | None = None
    ) -> Mapping:
        """Read a mapping file and check its digest.

        With no ``path``, the mapping beside this file is read and must match
        :data:`MAPPING_SHA256`. Another file is read only with its expected ``sha256``.
        """
        if path is None:
            path = Path(__file__).with_name(MAPPING_FILE)
            sha256 = MAPPING_SHA256
        elif sha256 is None:
            raise MappingError("a mapping file other than the published one needs its sha256")
        try:
            raw = Path(path).read_bytes()
        except OSError as exc:
            raise MappingError(f"cannot read mapping {os.fspath(path)!r}: {exc}") from exc
        digest = hashlib.sha256(raw).hexdigest()
        if digest != sha256.lower():
            raise MappingError(
                f"mapping {os.fspath(path)!r} has sha256 {digest}, expected {sha256}"
            )
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise MappingError(f"mapping {os.fspath(path)!r} is not JSON: {exc}") from exc
        return cls(document, digest=digest, name=Path(path).name)

    def rewrite(self, name: str) -> str | None:
        """The 2.0.0 name for ``name``, or None when it needs no change."""
        new = self._symbols.get(name)
        if new is not None:
            return new
        for old in self._module_order:
            if name == old or name.startswith(old + "."):
                return self._modules[old] + name[len(old) :]
        return None


def _validate_document(document: Any) -> None:
    if not isinstance(document, dict):
        raise MappingError("mapping is not a JSON object")
    if document.get("format_version") != FORMAT_VERSION:
        raise MappingError(f"mapping format_version is not {FORMAT_VERSION}")
    for key in ("source_release", "target_release"):
        if not isinstance(document.get(key), str):
            raise MappingError(f"mapping {key} is missing")
    seen: set[str] = set()
    for section in ("modules", "symbols"):
        rows = document.get(section)
        if not isinstance(rows, list):
            raise MappingError(f"mapping {section} is not a list")
        for row in rows:
            if not isinstance(row, dict) or sorted(row) != sorted(_ROW_FIELDS):
                raise MappingError(f"mapping {section} row {row!r} does not have {_ROW_FIELDS}")
            if not all(isinstance(row[k], str) for k in _ROW_FIELDS):
                raise MappingError(f"mapping {section} row {row!r} has a non-string field")
            for key in ("old", "new"):
                if not _DOTTED.fullmatch(row[key]):
                    raise MappingError(f"mapping {section} row names {row[key]!r}")
            if row["old"] in seen:
                raise MappingError(f"mapping names {row['old']!r} twice")
            seen.add(row["old"])


def _pointer(parts: Iterable[str | int]) -> str:
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


# ``to_dict(mode="db")`` writes ``metadata`` under the second name, and ``from_dict`` reads both.
_METADATA_KEYS = ("metadata", "node_metadata")


def _walk(
    value: Any, path: tuple[str | int, ...], mapping: Mapping, rewrites: list, problems: list
) -> Any:
    """Return ``value`` with its declared class fields rewritten, recording each change."""
    if isinstance(value, list):
        return [_walk(v, (*path, i), mapping, rewrites, problems) for i, v in enumerate(value)]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for key, item in value.items():
        out[key] = _walk(item, (*path, key), mapping, rewrites, problems)
    named = False
    for key in _METADATA_KEYS:
        metadata = out.get(key)
        if isinstance(metadata, dict) and "lion_class" in metadata:
            named = True
            new_metadata = dict(metadata)
            new_metadata["lion_class"] = _rewrite_name(
                metadata["lion_class"], (*path, key, "lion_class"), mapping, rewrites, problems
            )
            out[key] = new_metadata
    if named and "collections" in out and isinstance(out.get("item_type"), list):
        out["item_type"] = [
            _rewrite_name(name, (*path, "item_type", i), mapping, rewrites, problems)
            for i, name in enumerate(out["item_type"])
        ]
    return out


def _rewrite_name(
    name: Any, path: tuple[str | int, ...], mapping: Mapping, rewrites: list, problems: list
) -> Any:
    pointer = _pointer(path)
    if not isinstance(name, str) or not _DOTTED.fullmatch(name):
        problems.append(f"{pointer}: {name!r} is not a dotted class name")
        return name
    new = mapping.rewrite(name)
    if new is None:
        return name
    rewrites.append(Rewrite(pointer, name, new))
    return new


def convert_document(document: Any, mapping: Mapping) -> tuple[Any, list[Rewrite], list[str]]:
    """Convert one parsed JSON document: the result, the rewrites made and any problems."""
    rewrites: list[Rewrite] = []
    problems: list[str] = []
    converted = _walk(document, (), mapping, rewrites, problems)
    return converted, rewrites, problems


def _code_end(line: str) -> int:
    """Where the YAML comment on ``line`` starts, or the line's length when it has none."""
    quote: str | None = None
    index = 0
    while index < len(line):
        char = line[index]
        if quote == '"':
            if char == "\\":
                index += 2
                continue
            if char == '"':
                quote = None
        elif quote == "'":
            if char == "'":
                quote = None
        elif char in "\"'" and (index == 0 or line[index - 1] in _SCALAR_STARTS):
            quote = char
        elif char == "#" and (index == 0 or line[index - 1] in " \t"):
            return index
        index += 1
    return len(line)


def convert_settings_text(text: str, mapping: Mapping) -> tuple[str, list[Rewrite]]:
    """Rewrite the ``module:callable`` references of a settings file's text.

    Comments and every other character are kept. Each reference is looked up as the dotted
    name ``module.callable``, so a moved callable follows its symbol row and a callable of a
    moved module follows the module row.
    """
    rewrites: list[Rewrite] = []
    lines_out: list[str] = []
    for number, line in enumerate(text.splitlines(keepends=True), start=1):
        end = _code_end(line)
        code = line[:end]
        pieces: list[str] = []
        last = 0
        for match in _REFERENCE.finditer(code):
            old = f"{match['module']}:{match['attr']}"
            new_name = mapping.rewrite(f"{match['module']}.{match['attr']}")
            if new_name is None:
                continue
            new_module, _, new_attr = new_name.rpartition(".")
            new = f"{new_module}:{new_attr}"
            if new == old:
                continue
            pieces.append(code[last : match.start()])
            pieces.append(new)
            last = match.end()
            rewrites.append(Rewrite(f"line {number} column {match.start() + 1}", old, new))
        pieces.append(code[last:])
        lines_out.append("".join(pieces) + line[end:])
    return "".join(lines_out), rewrites


_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")


def _quoted(text: str) -> str:
    # A JSON string is a TOML string but for one character that TOML wants escaped.
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f")


def _key(path: tuple[str, ...]) -> str:
    return ".".join(part if _BARE_KEY.fullmatch(part) else _quoted(part) for part in path)


def _inline(value: Any, path: tuple[str, ...]) -> str:
    match value:
        case bool():
            return "true" if value else "false"
        case str():
            return _quoted(value)
        case int():
            if not -(2**63) <= value < 2**63:
                raise ValueError(f"{_key(path)}: {value} is beyond the 64 bits of a TOML integer")
            return repr(value)
        case float():
            return repr(value)
        case datetime() | date() | time():
            return value.isoformat()
        case list():
            return f"[{', '.join(_inline(item, path) for item in value)}]"
        case dict():
            _check_keys(value, path)
            rows = [f"{_key((k,))} = {_inline(item, (*path, k))}" for k, item in value.items()]
            return f"{{ {', '.join(rows)} }}" if rows else "{}"
    raise ValueError(f"{_key(path)}: TOML has no form for {type(value).__name__}")


def _check_keys(table: dict[Any, Any], path: tuple[str, ...]) -> None:
    for key in table:
        if not isinstance(key, str):
            raise ValueError(f"{_key(path) or 'the file'}: the key {key!r} is not text")


def _table_lines(table: dict[str, Any], path: tuple[str, ...]) -> Iterator[str]:
    """The lines of one table: its plain values first, as TOML asks, and then the tables in it."""
    _check_keys(table, path)
    inner = []
    for key, value in table.items():
        here = (*path, key)
        if isinstance(value, dict):
            inner.append((here, value, "[{}]"))
        elif isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
            inner.extend((here, item, "[[{}]]") for item in value)
        else:
            yield f"{_key((key,))} = {_inline(value, here)}"
    for here, value, header in inner:
        yield ""
        yield header.format(_key(here))
        yield from _table_lines(value, here)


def toml_text(document: dict[str, Any]) -> str:
    """``document`` as TOML text that ``tomllib`` reads back as an equal document.

    Raises ``ValueError``, naming the key, for a value TOML has no form for, such as ``None``.
    """
    return "\n".join(_table_lines(document, ())).lstrip("\n") + ("\n" if document else "")


def _holds_null(value: Any) -> bool:
    if isinstance(value, dict):
        value = list(value.values())
    return isinstance(value, list) and any(item is None or _holds_null(item) for item in value)


def _without_nulls(
    value: Any, path: tuple[str, ...], left_out: list[str], changed: list[str]
) -> Any:
    """``value`` without the keys that have no value, whose names go to ``left_out``.

    Two keys are not simply left out. lionagi 1.x reads ``plugins.<name>.enabled`` without a value as
    off, and a plugin without the key as on, so it is written as ``false`` and named in ``changed``.
    1.x reads a record under ``trusted_plugins`` that holds a key without a value as changed, where
    the same record without the key could read as trusted, so the whole record is left out: lionagi
    2 then asks to trust that plugin again.
    """
    if isinstance(value, list):
        return [_without_nulls(item, path, left_out, changed) for item in value]
    if not isinstance(value, dict):
        return value
    _check_keys(value, path)
    kept = {}
    for key, item in value.items():
        here = (*path, key)
        if item is None and key == "enabled" and len(path) == 2 and path[0] == "plugins":
            kept[key] = False
            changed.append(_key(here))
        elif item is None or (path == ("trusted_plugins",) and _holds_null(item)):
            left_out.append(_key(here))
        else:
            kept[key] = _without_nulls(item, here, left_out, changed)
    return kept


def _count_values(value: Any, limit: int) -> int:
    """The values ``value`` holds, itself included, counting one each time an alias names it.

    It stops past ``limit``, so a value that holds itself counts as more than ``limit``. A value is
    counted when it is found, before it waits to be looked into, so no more than ``limit`` values
    ever wait, however many times one list names itself.
    """
    count, waiting = 1, [value]
    while waiting and count <= limit:
        item = waiting.pop()
        if isinstance(item, dict):
            found = list(item.values())
        elif isinstance(item, list):
            found = item
        else:
            continue
        count += len(found)
        if count <= limit:
            waiting.extend(found)
    return count


class _RepeatedKeyError(Exception):
    """A key given twice in one mapping of a YAML file."""


class _TooManyValuesError(Exception):
    """Aliases or merges in a YAML file that stand for more values than it has characters."""


_TOO_MANY_VALUES = "its aliases stand for more values than the file has characters"


def _toml_of_yaml(text: str, left_out: list[str], changed: list[str]) -> str:
    """The TOML text of a YAML file with the values PyYAML reads in it."""
    import yaml

    limit = len(text) + 1

    class _Loader(yaml.SafeLoader):
        """PyYAML's safe loader, refusing a key given twice in one mapping and merges past ``limit``.

        PyYAML keeps the last of two equal keys, and it copies the entries of a merged mapping
        (``<<``) into the mapping that merges it while it reads. It calls ``flatten_mapping`` for
        every mapping it builds and for every mapping merged into one, so both checks run there: a
        mapping's own keys are checked once, before any merge is copied into it. Each value the
        file will hold counts once against one budget of ``limit``: a mapping's own entries when
        it is built, and a merged mapping's entries in the call that comes just before they are
        copied, so the copying stops before it does more work than that.
        """

        def __init__(self, stream):
            super().__init__(stream)
            self.own: dict[int, int] = {}
            self.merging = 0
            self.entries = 0

        def flatten_mapping(self, node):
            if id(node) not in self.own:
                seen = set()
                for key_node, _ in node.value:
                    if key_node.tag == "tag:yaml.org,2002:merge":
                        continue
                    key = self.construct_object(key_node, deep=True)
                    try:
                        repeated = key in seen
                    except TypeError:  # a key no mapping holds, which the constructor refuses
                        continue
                    if repeated:
                        line = key_node.start_mark.line + 1
                        raise _RepeatedKeyError(f"line {line}: the key {key!r} is given twice")
                    seen.add(key)
                self.own[id(node)] = sum(
                    key_node.tag != "tag:yaml.org,2002:merge" for key_node, _ in node.value
                )
            self.merging += 1
            try:
                super().flatten_mapping(node)
            finally:
                self.merging -= 1
            # Inside another call this mapping is merged, and its entries are copied next.
            self.entries += len(node.value) if self.merging else self.own[id(node)]
            if self.entries > limit:
                raise _TooManyValuesError

    try:
        # The loader is PyYAML's SafeLoader with one more refusal.
        document = yaml.load(text, Loader=_Loader)  # noqa: S506
    except _RepeatedKeyError as exc:
        raise ValueError(str(exc)) from None
    except _TooManyValuesError:
        raise ValueError(_TOO_MANY_VALUES) from None
    except yaml.YAMLError as exc:
        raise ValueError(str(exc)) from exc
    except RecursionError:
        raise ValueError("nested too deeply to read") from None
    except Exception as exc:  # what PyYAML lets through for a value its tag does not fit
        raise ValueError(f"PyYAML cannot read it: {type(exc).__name__}: {exc}") from exc
    try:
        if document is None:
            document = {}
        if not isinstance(document, dict):
            raise ValueError(f"the file holds a {type(document).__name__}, not a mapping")
        if _count_values(document, limit) > limit:
            raise ValueError(_TOO_MANY_VALUES)
        document = _without_nulls(document, (), left_out, changed)
        out = toml_text(document)
        out.encode("utf-8")  # an escaped lone surrogate parses, and no UTF-8 file can hold it
        same = tomllib.loads(out) == document
    except RecursionError:
        raise ValueError("nested too deeply to read") from None
    if not same:
        raise ValueError("the TOML text does not read back as the same values")
    return out


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _refuse_repeated_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # json.loads keeps only the last of two equal keys, so a copy would silently lose a value.
    document: dict[str, Any] = {}
    for key, value in pairs:
        if key in document:
            raise ValueError(f"the key {key!r} is repeated in one object")
        document[key] = value
    return document


def _loads(text: str) -> Any:
    return json.loads(
        text, parse_constant=_refuse_constant, object_pairs_hook=_refuse_repeated_keys
    )


def _dumps(document: Any) -> str:
    return json.dumps(document, ensure_ascii=False, allow_nan=False)


def _convert_json(text: str, mapping: Mapping) -> tuple[str, list[Rewrite], list[str]]:
    """Convert one JSON document's text; raises ValueError when no copy of it can be written."""
    try:
        converted, rewrites, problems = convert_document(_loads(text), mapping)
        out = _dumps(converted)
    except RecursionError:
        raise ValueError("nested too deeply to read") from None
    out.encode("utf-8")  # an escaped lone surrogate parses, and no UTF-8 file can hold it
    return out, rewrites, problems


def _convert_text(text: str, fmt: str, mapping: Mapping) -> tuple[str, list[Rewrite], list[str]]:
    """Convert a whole file's JSON text in ``fmt``; raises ValueError when it does not parse."""
    if fmt == "element-json":
        converted, rewrites, problems = _convert_json(text, mapping)
        return converted + "\n", rewrites, problems
    lines_out: list[str] = []
    rewrites = []
    problems = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            lines_out.append(line)
            continue
        try:
            converted, line_rewrites, line_problems = _convert_json(line, mapping)
        except ValueError as exc:
            raise ValueError(f"line {number}: {exc}") from exc
        rewrites.extend(Rewrite(f"line {number}{r.pointer}", r.old, r.new) for r in line_rewrites)
        problems.extend(f"line {number}: {p}" for p in line_problems)
        lines_out.append(converted)
    return "\n".join(lines_out) + ("\n" if lines_out else ""), rewrites, problems


def _format_of(path: Path, requested: str | None) -> str | None:
    if requested is not None:
        return requested if requested in FORMATS else None
    return _SUFFIX_FORMATS.get(path.suffix.lower())


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def convert_file(
    path: str | os.PathLike[str],
    output_dir: str | os.PathLike[str],
    mapping: Mapping,
    *,
    fmt: str | None = None,
) -> FileReport:
    """Convert one file into ``output_dir`` and report the outcome; the original is not changed.

    The copy is written with its record, ``<name>.migration.json``, beside it; each is created
    with the original's read, write and execute bits and none it lacks. Neither is written when the file is refused, and an existing
    copy or record is never replaced.
    """
    source = Path(path)
    report = FileReport(path=os.fspath(source), format=_format_of(source, fmt), status="refused")
    if report.format is None:
        report.problems.append(
            "unsupported format: pass --format or use .json, .jsonl, .yaml or .yml"
        )
        return report
    is_yaml = report.format == "settings-yaml"
    target = Path(output_dir) / (f"{source.stem}.toml" if is_yaml else source.name)
    record_path = Path(output_dir) / (source.name + RECORD_SUFFIX)
    try:
        if target.resolve() == source.resolve():
            report.problems.append("the output would replace the original")
            return report
        if target.exists():
            report.problems.append(f"{os.fspath(target)} already exists")
            return report
        if record_path.exists():
            report.problems.append(
                f"{os.fspath(record_path)} already exists without {target.name}, as a conversion "
                "that was stopped leaves it: delete it and convert again"
            )
            return report
        with open(source, encoding="utf-8", newline="") as handle:
            text = handle.read()
            # Read, write and execute bits only: a copy never inherits setuid, setgid or sticky.
            mode = stat.S_IMODE(os.fstat(handle.fileno()).st_mode) & 0o777
    except (OSError, UnicodeDecodeError) as exc:
        report.problems.append(f"cannot read: {exc}")
        return report
    try:
        if is_yaml:
            rewrites = []
            if source.stem != "plugin":  # the trust in a plugin is a hash of its manifest's values
                text_out, rewrites = convert_settings_text(text, mapping)
            else:
                text_out = text
            converted, problems = _toml_of_yaml(text_out, report.left_out, report.changed), []
        else:
            converted, rewrites, problems = _convert_text(text, report.format, mapping)
    except ModuleNotFoundError as exc:
        report.problems.append(
            f"cannot read YAML ({exc}): install PyYAML with 'pip install pyyaml'"
        )
        return report
    except ValueError as exc:
        report.problems.append(f"not {report.format}: {exc}")
        return report
    if problems:
        report.problems.extend(problems)
        return report
    if not is_yaml:
        # The converted file must convert again to itself before it is written.
        again, more, problems = _convert_text(converted, report.format, mapping)
        if more or problems or again != converted:
            report.problems.append("the converted file does not convert to itself")
            return report
    record = {
        "converter": "lionagi.migration",
        "converter_version": CONVERTER_VERSION,
        "mapping": mapping.name,
        "mapping_sha256": mapping.digest,
        "source_release": mapping.source_release,
        "target_release": mapping.target_release,
        "format": report.format,
        "source": os.fspath(source),
        "source_sha256": _sha256_text(text),
        "output": target.name,
        "output_sha256": _sha256_text(converted),
        "rewrites": [vars(r) for r in rewrites],
        "left_out": report.left_out,
        "changed": report.changed,
    }
    # The record goes first, so a copy never exists without it.
    try:
        _write_new(record_path, json.dumps(record, ensure_ascii=False, indent=2) + "\n", mode)
    except FileExistsError:
        report.problems.append(f"{os.fspath(record_path)} already exists")
        return report
    try:
        _write_new(target, converted, mode)
    except FileExistsError:
        record_path.unlink(missing_ok=True)
        report.problems.append(f"{os.fspath(target)} already exists")
        return report
    except BaseException:
        record_path.unlink(missing_ok=True)
        raise
    report.rewrites = rewrites
    report.output = os.fspath(target)
    report.record = os.fspath(record_path)
    report.status = "converted" if rewrites or is_yaml else "unchanged"
    return report


# What os.link raises on a file system that has no hard links.
_NO_HARD_LINKS = frozenset(
    code
    for code in (
        getattr(errno, "EPERM", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOSYS", None),
    )
    if code is not None
)


def _write_new(target: Path, text: str, mode: int) -> None:
    """Write ``text`` to ``target`` with permission bits ``mode``, raising ``FileExistsError``
    if ``target`` exists.

    The text is written to a temporary file beside ``target``, which is then hard-linked to
    ``target``. A link never replaces a path, so a file another process creates there after
    the caller's check is kept, and an interrupted write leaves no ``target``. Where the file
    system has no hard links, ``target`` is created exclusively and written in place.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            # Before the text goes in: the temporary file is 0600, broader than an original
            # without an owner write bit. The descriptor stays writable whatever the bits.
            _set_mode(handle.fileno(), temp, mode)
            handle.write(text)
        try:
            os.link(temp, target)
        except FileExistsError:
            raise
        except OSError as exc:
            if exc.errno not in _NO_HARD_LINKS:
                raise
            _write_exclusively(target, text, mode)
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass


def _write_exclusively(target: Path, text: str, mode: int) -> None:
    # Created with no bit beyond ``mode`` (the umask can only remove some), so the text is never
    # readable more broadly than the original while it is written.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(target, flags, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            _set_mode(handle.fileno(), target, mode)
            handle.write(text)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def _set_mode(fd: int, path: Path | str, mode: int) -> None:
    """Give the open file ``fd`` exactly the permission bits ``mode``.

    The bits go on the descriptor, so a name replaced by a link in the meantime cannot carry
    them to another file. ``path`` is used only where ``os.fchmod`` does not exist (Windows
    before Python 3.13), where the bits mean little.
    """
    if hasattr(os, "fchmod"):
        os.fchmod(fd, mode)
    else:
        os.chmod(path, mode)


def convert_files(
    paths: Iterable[str | os.PathLike[str]],
    output_dir: str | os.PathLike[str],
    mapping: Mapping,
    *,
    fmt: str | None = None,
) -> Iterator[FileReport]:
    """Convert each of ``paths`` into ``output_dir``; an empty selection yields nothing."""
    for path in paths:
        yield convert_file(path, output_dir, mapping, fmt=fmt)


def main(argv: list[str] | None = None) -> int:
    """Run the command line; returns 0, 1 when a file was refused, 2 on a mapping error."""
    parser = argparse.ArgumentParser(
        prog="python -m lionagi.migration",
        description="Convert stored lionagi 1.x names to their lionagi 2.0.0 names.",
        epilog=(
            "This converts files. To list the old names a SQLite or PostgreSQL state store "
            "holds, without changing it, run 'li state report-old-names' of lionagi 1.x."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    convert = commands.add_parser("convert", help="convert files into an output directory")
    convert.add_argument("paths", nargs="*", help="files to convert; the originals are kept")
    convert.add_argument("--output-dir", required=True, help="where the converted copies go")
    convert.add_argument("--format", choices=FORMATS, help="the format of every input file")
    convert.add_argument("--mapping", help="a mapping file other than the published one")
    convert.add_argument("--mapping-sha256", help="the expected sha256 of --mapping")
    commands.add_parser("mapping", help="print the published mapping's releases and digest")
    args = parser.parse_args(argv)
    try:
        mapping = Mapping.load(
            getattr(args, "mapping", None), sha256=getattr(args, "mapping_sha256", None)
        )
    except MappingError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    header = {
        "converter_version": CONVERTER_VERSION,
        "mapping": mapping.name,
        "mapping_sha256": mapping.digest,
        "source_release": mapping.source_release,
        "target_release": mapping.target_release,
    }
    if args.command == "mapping":
        print(json.dumps(header, indent=2))
        return 0
    reports = [
        r.as_dict() for r in convert_files(args.paths, args.output_dir, mapping, fmt=args.format)
    ]
    print(json.dumps({**header, "files": reports}, ensure_ascii=False, indent=2))
    return 1 if any(r["status"] == "refused" for r in reports) else 0


if __name__ == "__main__":
    raise SystemExit(main())
