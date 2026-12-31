# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What `Session.flow_stream` tells of an operation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = ("FlowEvent",)


@dataclass(slots=True)
class FlowEvent:
    """One operation of a flow, once it is over."""

    operation_id: str
    name: str
    status: str  # "completed" | "failed" | "skipped" | "cancelled"
    result: Any
    spawned: bool = False  # whether the flow added it

    @property
    def ok(self) -> bool:
        return self.status == "completed"
