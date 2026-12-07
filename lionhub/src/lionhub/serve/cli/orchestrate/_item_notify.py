# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Sending a written graph's item events through the run's own notifier (ADR-0069
Amendment 6 H8).

An item event is sent by the exec adapter the run's terminal notice was registered with,
built again from the same resolved spec, and never through the terminal-callback registry:
an item is not a terminal entity of the run. Each event is sent until it is delivered or
:data:`ITEM_DELIVERY_ATTEMPTS` attempts have failed, every attempt under the event's own id.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from lionhub.state.lifecycle.callbacks import (
    HANDLER_BUDGET_SECONDS,
    EntityRef,
    RunTerminalEnvelope,
)
from lionhub.state.lifecycle.notify_settings import ResolvedNotifyHandler, build_handler

from ._notify import _legacy_argv_env_builders

__all__ = (
    "ITEM_DELIVERY_ATTEMPTS",
    "ITEM_DELIVERY_PAUSES",
    "ITEM_DELIVERY_WAIT_SECONDS",
    "ItemSender",
)

# How many times an item event is sent before its delivery is recorded failed, and the pause
# before each attempt after the first.
ITEM_DELIVERY_ATTEMPTS = 3
ITEM_DELIVERY_PAUSES = (1.0, 4.0)
# The longest one event's sending takes: every attempt's adapter budget and both pauses. A
# run waits this long for its item events before its own terminal notice.
ITEM_DELIVERY_WAIT_SECONDS = ITEM_DELIVERY_ATTEMPTS * HANDLER_BUDGET_SECONDS + sum(
    ITEM_DELIVERY_PAUSES
)
# The variable a `--notify` adapter finds an item event's id in.
_EVENT_ID_ENV = "LIONAGI_NOTIFY_EVENT_ID"
# Patched by tests that check the pauses without waiting them out.
_sleep = asyncio.sleep


@dataclass(frozen=True)
class ItemSender:
    """The run's own notifier, as the resolved spec its terminal notice was registered
    from, for the run's item events (H8).

    *legacy* is a ``--notify`` adapter: its argv's ``{status}`` takes the item's status, and
    its environment carries the event's payload, status and id and the run's invocation id.
    A settings adapter gets the payload on stdin only, which holds the event id under
    ``item.event_id``.
    """

    resolved: ResolvedNotifyHandler
    legacy: bool = False
    invocation_id: str | None = None

    @property
    def sends(self) -> bool:
        """Whether this notifier sends an item event: an exec adapter does, and a python
        adapter is never called for one."""
        return self.resolved.argv is not None

    async def send(self, event: dict[str, Any]) -> dict[str, Any]:
        """Send *event* until it is delivered or every attempt has failed, pausing
        :data:`ITEM_DELIVERY_PAUSES` between attempts.

        Returns the delivery to record: ``delivered`` with the attempts it took, or
        ``failed`` with the attempts and the last attempt's reason and exit code. An attempt
        is delivered when the adapter exits 0; one that exits otherwise, outlives its budget
        or cannot be started has failed.
        """
        payload = event["payload"]
        outcome: dict[str, Any] = {}

        def exited(*, ok: bool, exit_code: int | None, stderr_text: str | None) -> str | None:
            reason = None if ok else "exec_adapter_nonzero_exit"
            outcome.update(ok=ok, reason=reason, exit_code=exit_code)
            return None

        def timed_out() -> None:
            outcome.update(ok=False, reason="exec_adapter_timeout", exit_code=None)

        def not_run(reason: str) -> None:
            outcome.update(ok=False, reason=reason, exit_code=None)

        def payload_fn(_envelope: RunTerminalEnvelope) -> dict[str, Any]:
            return payload

        argv_fn, env_fn = self._legacy_builders(payload_fn) if self.legacy else (None, None)
        handler = build_handler(
            self.resolved,
            payload_fn=payload_fn,
            argv_fn=argv_fn,
            env_fn=env_fn,
            outcome_fn=exited,
            on_timeout=timed_out,
            on_exec_failure=not_run,
        )
        assert handler is not None  # an exec adapter always builds
        envelope = RunTerminalEnvelope(
            event_id=event["event_id"],
            entity=EntityRef(kind="item", id=event["scope"]),
            previous_status=None,
            terminal_status=payload["status"],
            reason_code=payload.get("reason_code") or "",
            occurred_at=time.time(),
        )
        for attempt in range(1, ITEM_DELIVERY_ATTEMPTS + 1):
            outcome.clear()
            await handler(envelope)
            if outcome.get("ok"):
                return {"state": "delivered", "attempts": attempt}
            if attempt < ITEM_DELIVERY_ATTEMPTS:
                await _sleep(ITEM_DELIVERY_PAUSES[attempt - 1])
        return {
            "state": "failed",
            "attempts": ITEM_DELIVERY_ATTEMPTS,
            "reason": outcome.get("reason"),
            "exit_code": outcome.get("exit_code"),
        }

    def _legacy_builders(self, payload_fn: Any) -> tuple[Any, Any]:
        """A ``--notify`` adapter's argv and environment builders for an item event: the
        run's own, with the event's id added to the environment."""
        argv_fn, legacy_env = _legacy_argv_env_builders(
            payload_fn, invocation_id=self.invocation_id
        )

        def env_fn(envelope: RunTerminalEnvelope) -> dict[str, str]:
            return {**legacy_env(envelope), _EVENT_ID_ENV: envelope.event_id}

        return argv_fn, env_fn
