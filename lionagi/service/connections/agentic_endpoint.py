# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, ClassVar

from .endpoint import Endpoint
from .endpoint_config import EndpointConfig

__all__ = ("AgenticEndpoint",)

# A stored session id is restored only as a UUID in its canonical lowercase form, the shape of the
# ids the Claude Code CLI issues. A value read from a file in any other shape restores nothing, so
# it can never become a flag or any other argument of the spawned CLI.
_SESSION_ID_SHAPE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

# What the Claude Code CLI says when asked to resume a session it holds no transcript of.
_UNHELD_SESSION_TEXT = "no conversation found with session id"

# The keys of a call's metadata that say how its turn continued the conversation and which
# session or thread the CLI reported for it, copied onto the turn's response.
_TURN_CONTINUATION_KEYS = ("continuation", "provider_session_id")


class _OneOff:
    """A call a branch makes that is no part of its conversation, such as a parse repair: it continues
    no session, and the one it runs in is not kept."""

    def __init__(self, branch: Any):
        self.branch = branch


# Whose conversation a CLI call is part of: the id of the branch that makes it, a ``_OneOff``, or None
# for a call made outside a branch. An endpoint keeps it beside the session id, since branches that
# share a model share the endpoint.
_conversation: ContextVar[Any] = ContextVar("cli_conversation", default=None)


@contextmanager
def _in_conversation(owner: Any) -> Iterator[None]:
    """Make the calls inside part of ``owner``'s conversation; a branch's one-off call stays one."""
    held = _conversation.get()
    if isinstance(held, _OneOff) and held.branch == owner:
        yield
        return
    token = _conversation.set(owner)
    try:
        yield
    finally:
        _conversation.reset(token)


def _conversation_of(endpoint: Any) -> Any:
    """Whose conversation a call to ``endpoint`` made here is part of. A call made outside a branch goes
    on in the session the endpoint holds, so it is part of that one's."""
    owner = _conversation.get()
    if owner is None and isinstance(endpoint, AgenticEndpoint):
        return endpoint._session_owner
    return owner


def _turn_continuation(api_call: Any) -> dict[str, Any]:
    """The continuation keys ``api_call`` recorded in its metadata, for the turn's response."""
    metadata = getattr(api_call, "metadata", None)
    if not isinstance(metadata, dict):
        return {}
    return {key: metadata[key] for key in _TURN_CONTINUATION_KEYS if key in metadata}


class AgenticEndpoint(Endpoint):
    """Base for CLI/in-process agentic endpoints; subclasses implement ``stream()`` yielding ``StreamChunk``."""

    is_cli: ClassVar[bool] = True

    # Early-streaming transports gate run.py's default first-output and
    # between-chunk liveness watchdogs.
    # See docs/internals/runtime.md.
    streams_first_output_early: ClassVar[bool] = False

    # Whether ``restore_session_id`` restores a stored id. Only the Claude Code CLI sets it: the
    # refusal of a stored id the CLI no longer holds is recognized and recovered for that CLI alone.
    restores_session_id: ClassVar[bool] = False

    # Whether the CLI continues a session it reported when a later request names that session, so
    # the request carries only the new instruction. The stored id is put into a request only for an
    # endpoint that sets this; any other endpoint is sent the whole conversation every turn. Each
    # call records which it was as ``metadata["continuation"]``: ``"native"`` (the request named a
    # session to continue), ``"replay"`` (it carried the whole conversation) or ``"resume_failed"``
    # (the CLI refused the session the request named). A streamed turn sent again with the whole
    # conversation after such a refusal is marked ``"resume_failed"`` too, although its own
    # request named no session.
    continues_natively: ClassVar[bool] = False
    # The request fields whose value makes a request continue a session rather than start one.
    continuation_fields: ClassVar[tuple[str, ...]] = ("resume",)

    DEFAULT_CONCURRENCY_LIMIT: ClassVar[int] = 3
    DEFAULT_QUEUE_CAPACITY: ClassVar[int] = 10

    def __init__(self, config: dict | EndpointConfig = None, **kwargs):
        super().__init__(config=config, **kwargs)
        self._session_id: str | None = None
        self._session_id_reported = False
        self._session_owner: Any = None

    def prepare_run_request(
        self, request_kwargs: dict[str, Any], *, stream_timeout: int | float | None
    ) -> None:
        """Prepare streaming run arguments in place before the SDK builds a request."""

    @property
    def provider_session_id(self) -> str | None:
        return self._session_id

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @session_id.setter
    def session_id(self, value: str | None):
        """Set the id the CLI reported in this process; None clears it.

        Set during a branch's call, the session is that branch's, and no other branch's call
        continues it; set outside one, it is continued by the first branch that calls. A call that
        is no part of a conversation sets nothing.
        """
        owner = _conversation.get()
        if isinstance(owner, _OneOff):
            return
        self._session_id = value
        self._session_id_reported = value is not None
        self._session_owner = owner if value is not None else None

    def _claim_session(self, owner: Any) -> str | None:
        """The id a call that is part of ``owner``'s conversation continues, or None.

        A session no branch owns yet becomes the asking branch's here, before its request is sent,
        so another branch whose call overlaps this one does not continue it too.
        """
        if isinstance(owner, _OneOff):
            return None
        if owner is not None and self._session_id:
            if self._session_owner is None:
                self._session_owner = owner
            elif self._session_owner != owner:
                return None
        return self._session_id or None

    def restore_session_id(self, value: Any) -> None:
        """Set the id a snapshot stored, which the next request resumes.

        Only an endpoint class with ``restores_session_id`` set restores an id, and only a string
        in the lowercase UUID shape the CLI issues is an id. Any other value, a flag or a
        non-string included, and any value given to an endpoint that does not opt in, restores
        nothing, without an error, and leaves the endpoint with no id to resume. Unlike
        ``session_id``, this does not mark the id as reported by the CLI in this process, so
        ``reported_session_id`` stays None until the stream reports one.
        """
        is_id = (
            self.restores_session_id
            and isinstance(value, str)
            and _SESSION_ID_SHAPE.fullmatch(value) is not None
        )
        self._session_id = value if is_id else None
        self._session_id_reported = False
        self._session_owner = None

    @property
    def reported_session_id(self) -> str | None:
        """The session id the CLI reported in this process, or None.

        An id restored from a snapshot is not one until the stream reports an id, the same or a
        new one. ``session_id`` returns the id to resume, restored or reported.
        """
        return self._session_id if self._session_id_reported else None

    def to_dict(self):
        """The endpoint's serialized form, with the CLI's session id once it has one.

        ``iModel.from_dict`` reads the id back, so a model restored from a snapshot continues
        the CLI's own session instead of starting one.
        """
        data = super().to_dict()
        if isinstance(self._session_id, str) and self._session_id:
            data["session_id"] = self._session_id
        return data

    def _create_http_session(self, client_kwargs=None):
        raise NotImplementedError("Agentic endpoints do not use HTTP sessions")

    async def _call_http(self, *a, **kw):
        raise NotImplementedError("Agentic endpoints do not use HTTP")

    async def _stream_http(self, payload: dict, headers: dict, **kwargs):
        raise NotImplementedError("Agentic endpoints do not use HTTP streaming")
