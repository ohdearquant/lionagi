"""What is told around a model call (ADR-0161 D2): `model.asked` and `model.answered` on the bus of the Branch's
actor. A field holds a name, a count or an error's class, and never a text a provider sent: subscribers write these
down."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from .branch import Branch

__all__ = ("Notices",)

_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")
# a key set in the place of a model or a provider has an identifier's shape too
_CREDENTIAL = re.compile(
    r"(?i)(?:bearer[\s_-]|basic[\s_-]|sk-|sk_|pk-|pk_|rk_|ak_|api[_-]?key|"
    r"token[_-]|secret[_-]|ghp_|gho_|ghs_|ghr_|github_pat_|xox[baprs]-|gsk_|hf_|aiza|akia)"
)


class Notices:
    """The two events of one chat. The one after the call follows the one before it whatever happened between,
    and is not told when that one was not."""

    def __init__(self, branch: Branch, model: Any) -> None:
        self._branch = branch
        self._model = getattr(model, "model", None) or ""
        self._provider = getattr(model, "provider", None) or ""
        self._open = False

    def before(self) -> None:
        """Told once until the call it is before is over."""
        if self._open:
            return
        self._open = True
        self._branch.actor.bus.emit("model.asked", **self._names())

    def after(
        self,
        status: Literal["completed", "failed", "error"],
        *,
        error: BaseException | None = None,
        latency_ms: float | None = None,
        tokens: dict[str, int] | None = None,
    ) -> None:
        if self._open:
            self._open = False
            self._branch.actor.bus.emit(
                "model.answered",
                **self._names(),
                status=status,
                latency_ms=latency_ms,
                tokens=tokens,
                error=None if error is None else type(error).__name__,
            )

    def _names(self) -> dict[str, str]:
        return {"model": _identifier(self._model), "provider": _identifier(self._provider)}


def _identifier(value: Any) -> str:
    named = isinstance(value, str) and _IDENTIFIER.fullmatch(value) and not _CREDENTIAL.match(value)
    return value if named else "unknown"
