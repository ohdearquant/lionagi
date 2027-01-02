# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Where lionagi's own directory is. It imports the standard library alone."""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ("LIONAGI_HOME",)

LIONAGI_HOME: Path = Path(os.environ.get("LIONAGI_HOME") or Path.home() / ".lionagi").expanduser()
