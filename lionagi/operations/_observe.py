# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Transport-neutral observer concerns: emission and control — safe to call from any path."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lionagi.conversation import Branch
    from lionagi.protocols.messages.message import RoledMessage


async def emit_message(branch: Branch, msg: RoledMessage) -> None:
    """Emit a branch message onto the session bus. No-op with no observer."""
    if getattr(branch, "_observer", None) is None:
        return
    from lionagi.session.signal import MessageAdded

    await branch.emit(MessageAdded(data=msg))
