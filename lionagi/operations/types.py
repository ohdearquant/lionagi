# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Why an answer is not in the form that was asked for."""

from typing import Any, ClassVar, Literal

__all__ = (
    "ExtractionError",
    "HandleValidation",
    "ParseError",
    "ParseFailureKind",
    "SchemaRejectedError",
    "UnparsedResponse",
)

HandleValidation = Literal["raise", "return_value", "return_none"]

# "extraction": the text never yielded JSON (prompt/model at fault).
# "validation": JSON was recovered but the schema refused it (schema/data at fault).
ParseFailureKind = Literal["extraction", "validation"]


class ParseError(ValueError):
    """A response could not be turned into the requested model.

    Subclasses ``ValueError`` so existing ``except ValueError`` handlers keep
    working; ``kind`` is what lets a caller tell the two causes apart.
    """

    kind: ClassVar[ParseFailureKind]

    def __init__(self, message: str, *, validation_error: Exception | None = None):
        super().__init__(message)
        self.validation_error = validation_error


class ExtractionError(ParseError):
    """No JSON could be recovered from the text at all."""

    kind: ClassVar[ParseFailureKind] = "extraction"


class SchemaRejectedError(ParseError):
    """JSON was recovered intact, but it does not satisfy the response model.

    ``validation_error`` carries the underlying pydantic error, which names the
    offending field and value.
    """

    kind: ClassVar[ParseFailureKind] = "validation"


class UnparsedResponse(str):
    """The raw model text, returned when parsing gave up.

    Subclasses ``str`` so callers that only ever wanted the text are unaffected
    — equality, formatting and ``isinstance(x, str)`` all behave as before —
    while ``failure_kind``, ``validation_error`` and ``reason`` make the reason
    reachable without a second round trip.
    """

    __slots__ = ("failure_kind", "validation_error", "reason")

    def __new__(
        cls,
        text: str,
        *,
        failure_kind: ParseFailureKind,
        validation_error: Exception | None = None,
        reason: str | None = None,
    ) -> "UnparsedResponse":
        obj = super().__new__(cls, text)
        obj.failure_kind = failure_kind
        obj.validation_error = validation_error
        obj.reason = reason
        return obj

    def __getnewargs_ex__(self) -> tuple[tuple[str], dict[str, Any]]:
        # Without this, copy/deepcopy/pickle call __new__(text) alone and
        # raise on the keyword-only arguments.
        return (str(self),), {
            "failure_kind": self.failure_kind,
            "validation_error": self.validation_error,
            "reason": self.reason,
        }
