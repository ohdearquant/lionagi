# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import Any, ClassVar

__all__ = (
    "LionError",
    "NotFoundError",
    "OperationError",
    "ExecutionError",
    "RequestRefusedError",
    "ConfigurationError",
    "EmptyOutgoingContentError",
    "InputTokenCapError",
    "ItemNotFoundError",
)


class LionError(Exception):
    default_message: ClassVar[str] = "LionAGI error"
    default_status_code: ClassVar[int] = 500
    __slots__ = ("message", "details", "status_code")

    def __init__(
        self,
        message: str | None = None,
        *,
        details: dict[str, Any] | None = None,
        status_code: int | None = None,
        cause: Exception | None = None,
    ):
        super().__init__(message or self.default_message)
        if cause:
            self.__cause__ = cause  # preserves traceback
        self.message = message or self.default_message
        self.details = details or {}
        self.status_code = status_code or type(self).default_status_code

    def to_dict(self, *, include_cause: bool = False) -> dict[str, Any]:
        data = {
            "error": self.__class__.__name__,
            "message": self.message,
            "status_code": self.status_code,
            **({"details": self.details} if self.details else {}),
        }
        if include_cause and (cause := self.get_cause()):
            data["cause"] = repr(cause)
        return data

    def get_cause(self) -> Exception | None:
        """Get the cause of this error, if any."""
        return self.__cause__ if hasattr(self, "__cause__") else None


class NotFoundError(LionError):
    """Exception raised when an item is not found."""

    default_message = "Item not found"
    default_status_code = 404
    __slots__ = ()


class OperationError(LionError, ValueError):
    pass


class ExecutionError(LionError, RuntimeError):
    pass


class RequestRefusedError(ExecutionError):
    """A `before_model` hook refused a request, so the model was not asked. The text is the hook's reason. For a
    hook that raised it names the hook and the class of the error, which is the ``__cause__``."""

    default_message = "A hook refused the request"
    default_status_code = 403
    __slots__ = ()


class ConfigurationError(LionError, ValueError):
    """Exception raised when configuration is invalid."""

    default_message = "Invalid configuration"
    default_status_code = 500
    __slots__ = ()


class EmptyOutgoingContentError(LionError, ValueError):
    """Raised when a model call is about to go out with no user content
    despite a non-empty instruction having been supplied."""

    default_message = "Assembled outgoing message content is empty"
    default_status_code = 500
    __slots__ = ()


class InputTokenCapError(ExecutionError):
    """A request is over the input tokens its model may be given, the ``max_input_tokens`` of the model or what a run may
    hold, so the model was not asked. ``details`` has the ``reason``, which is ``"context"``, and the ``turns`` before it."""

    default_message = "Request input exceeds max_input_tokens"
    default_status_code = 400
    __slots__ = ()


ItemNotFoundError = NotFoundError
