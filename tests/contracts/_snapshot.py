# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Read and regenerate frozen expectations with named, fixture-local fragments."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

DATA_DIR = Path(__file__).parent / "data"
_SURFACES = ("cli", "http", "mcp")
_REF = "@fixture/"


def expand(value, fragments, trail=()):
    if isinstance(value, str):
        if value.startswith("@@"):
            return value[1:]
        if value.startswith(_REF):
            name = value[len(_REF) :]
            if name not in fragments:
                raise ValueError(f"Unknown snapshot fragment {name!r}")
            if name in trail:
                raise ValueError(f"Cyclic snapshot fragments: {' -> '.join((*trail, name))}")
            return expand(fragments[name], fragments, (*trail, name))
    if isinstance(value, dict):
        return {key: expand(item, fragments, trail) for key, item in value.items()}
    if isinstance(value, list):
        return [expand(item, fragments, trail) for item in value]
    return value


def compact(value, fragments):
    # The spelling includes key order and numeric types. Expansion therefore
    # reproduces the pretty-printed capture, including e.g. 1.0 versus 1.
    names = {json.dumps(expand(item, fragments)): name for name, item in fragments.items()}

    def visit(item):
        if isinstance(item, (list, dict)):
            name = names.get(json.dumps(item))
            if name is not None:
                return _REF + name
            if isinstance(item, list):
                return [visit(child) for child in item]
            return {key: visit(child) for key, child in item.items()}
        if isinstance(item, str) and item.startswith("@"):
            return "@" + item
        return item

    return visit(value)


def _read(name):
    return json.loads((DATA_DIR / f"{name}.json").read_text(encoding="utf-8"))


def load_baseline(name):
    snapshot = _read(name)
    if name in _SURFACES:
        return expand(snapshot, _read(f"{name}.fragments"))
    return snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("expand").add_argument("surface", choices=_SURFACES)
    writer = commands.add_parser("compact")
    writer.add_argument("surface", choices=_SURFACES)
    writer.add_argument("capture", type=Path)
    args = parser.parse_args()
    if args.operation == "expand":
        result = load_baseline(args.surface)
    else:
        capture = json.loads(args.capture.read_text(encoding="utf-8"))
        result = compact(capture, _read(f"{args.surface}.fragments"))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
