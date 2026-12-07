# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The shared chat request schema is provider knowledge, so no core module names it.

It lives in ``lionhub.providers._chat_schemas``. The move table keeps its two old import paths
working until 2.0, so ``lionagi/_moved.py`` is the one core file that names it.
"""

from __future__ import annotations

from pathlib import Path

CORE = Path(__file__).resolve().parents[3] / "lionagi"


def test_no_core_module_names_the_chat_schema_outside_the_move_table():
    named = sorted(
        path.relative_to(CORE).as_posix()
        for path in CORE.rglob("*.py")
        if "_chat_schemas" in path.read_text(encoding="utf-8")
    )
    # The move table must be found, so an empty walk cannot pass.
    assert named == ["_moved.py"]
    assert not (CORE / "service" / "connections" / "_chat_schemas.py").exists()
