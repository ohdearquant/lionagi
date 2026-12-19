#!/usr/bin/env python3
"""Write the lionagi 2.0.0 migration mapping from the 1.x move table and symbol forwards.

The mapping is the data ``lionagi.migration`` converts stored references with (ADR-0145 D2).
It is generated, never edited: each module row is a row of ``lionagi._moved.MOVED`` with its
four fields, and each symbol row is one name a 1.x module forwards to a module the prefix rule
would not reach. A symbol row's ``deprecated_in`` is the one of the module row its forwarding
goes through.

Run from the repository root::

    python scripts/generate_migration_mapping.py          # rewrite the mapping file
    python scripts/generate_migration_mapping.py --check  # exit 1 if the file differs
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAPPING_PATH = ROOT / "lionagi" / "migration" / "mapping-2.0.0.json"
SOURCE_RELEASE = "1.5.0"
TARGET_RELEASE = "2.0.0"
FORMAT_VERSION = 1


def _module_row(old: str):
    from lionagi import _moved

    row = _moved._row(old)
    if row is None:
        raise SystemExit(f"no move table row covers {old!r}")
    return row


def _symbol_rows() -> list[dict[str, str]]:
    import lionagi
    from lionagi.hooks import builtins
    from lionagi.service import providers
    from lionhub.serve.cli import registration

    rows: list[tuple[str, str, str]] = []
    # Each entry: the old qualified name, the new one, and the module row it forwards through.
    for name in builtins._PERSISTENCE_HANDLER_NAMES:
        rows.append(
            (
                f"lionagi.hooks.builtins.{name}",
                f"{_module_row(builtins._PERSISTENCE_HANDLERS_OLD_MODULE).new}.{name}",
                builtins._PERSISTENCE_HANDLERS_OLD_MODULE,
            )
        )
    for name in providers._MODEL_SPEC_NAMES:
        rows.append(
            (
                f"lionagi.service.providers.{name}",
                f"{_module_row(providers._MODEL_SPEC_OLD_MODULE).new}.{name}",
                providers._MODEL_SPEC_OLD_MODULE,
            )
        )
    for name in lionagi._LNDL_ROOT_NAMES:
        rows.append(
            (f"lionagi.{name}", f"{_module_row('lionagi.lndl').new}.{name}", "lionagi.lndl")
        )
    for name, (target, _removed_in) in registration._DEPRECATED_ALIASES.items():
        rows.append((f"{registration._OLD_NAME}.{name}", target, registration._OLD_NAME))

    symbols = []
    for old, new, through in rows:
        row = _module_row(through)
        symbols.append(
            {
                "old": old,
                "new": new,
                "deprecated_in": row.deprecated_in,
                "removed_in": row.removed_in,
            }
        )
    return sorted(symbols, key=lambda r: r["old"])


def build_mapping() -> dict:
    """The mapping document, without its digest."""
    from lionagi import _moved

    modules = [
        {
            "old": row.old,
            "new": row.new,
            "deprecated_in": row.deprecated_in,
            "removed_in": row.removed_in,
        }
        for row in _moved.MOVED
    ]
    return {
        "format_version": FORMAT_VERSION,
        "source_release": SOURCE_RELEASE,
        "target_release": TARGET_RELEASE,
        "modules": sorted(modules, key=lambda r: r["old"]),
        "symbols": _symbol_rows(),
    }


def render(mapping: dict) -> str:
    return json.dumps(mapping, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="exit 1 if the file differs")
    args = parser.parse_args(argv)
    text = render(build_mapping())
    if args.check:
        current = MAPPING_PATH.read_text(encoding="utf-8") if MAPPING_PATH.exists() else None
        if current != text:
            print(
                f"{MAPPING_PATH.relative_to(ROOT)} is out of date; regenerate it", file=sys.stderr
            )
            return 1
        return 0
    MAPPING_PATH.parent.mkdir(parents=True, exist_ok=True)
    MAPPING_PATH.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
