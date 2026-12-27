"""What is told around a model call (ADR-0161 D2): `model.asked` and `model.answered` on the bus of the Branch's
actor, and on a hook bus attached to the Branch the points lionagi 1.x tells. A field about the call holds a
name, a count or an error's class, and never a text a provider sent: observers write these down."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from lionagi.protocols.messages import Instruction

    from .branch import Branch

__all__ = ("Notices",)

_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")
# a key set in the place of a model or a provider has an identifier's shape too
_CREDENTIAL = re.compile(
    r"(?i)(?:bearer[\s_-]|basic[\s_-]|sk-|sk_|pk-|pk_|rk_|ak_|api[_-]?key|"
    r"token[_-]|secret[_-]|ghp_|gho_|ghs_|ghr_|github_pat_|xox[baprs]-|gsk_|hf_|aiza|akia)"
)


class Notices:
    """The points of one chat. The one after the call follows the one before it whatever happened between,
    and is not told when that one was not."""

    def __init__(self, branch: Branch, model: Any) -> None:
        self._branch = branch
        self._model = getattr(model, "model", None) or ""
        self._provider = getattr(model, "provider", None) or ""
        self._open = False

    async def submitted(self, instruction: Instruction) -> None:
        if (
            self._branch._hooks is not None
        ):  # rendered for a bus only: images are checked when they are
            await self._tell(
                "USER_PROMPT_SUBMIT",
                prompt=str(instruction.rendered),
                model=str(self._model),
                permission_mode="default",
            )

    async def before(self) -> None:
        """Told once until the call it is before is over."""
        if self._open:
            return
        await self._tell("API_PRE_CALL", **self._names())
        self._open = True
        self._branch.actor.bus.emit("model.asked", **self._names())

    async def after(
        self,
        status: Literal["completed", "failed", "error"],
        *,
        error: BaseException | None = None,
        latency_ms: float | None = None,
        tokens: dict[str, int] | None = None,
    ) -> None:
        if self._open:
            self._open = False
            said = {
                **self._names(),
                "status": status,
                "latency_ms": latency_ms,
                "tokens": tokens,
                "error": None if error is None else type(error).__name__,
            }
            self._branch.actor.bus.emit("model.answered", **said)
            await self._tell("API_POST_CALL", **said)

    def _names(self) -> dict[str, str]:
        return {"model": _identifier(self._model), "provider": _identifier(self._provider)}

    async def _tell(self, point: str, **fields: Any) -> None:
        branch = self._branch
        if branch._hooks is not None:
            from lionagi.hooks.bus import HookPoint  # which loads much that a chat has no use for

            await branch._hooks.emit(
                HookPoint[point],
                session_id=str(branch._owning_session_id or branch.id),
                branch_id=str(branch.id),
                **fields,
            )


def _identifier(value: Any) -> str:
    named = isinstance(value, str) and _IDENTIFIER.fullmatch(value) and not _CREDENTIAL.match(value)
    return value if named else "unknown"
