# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``TestBranch`` and ``scripted_imodel`` — ergonomic builders for scripted-endpoint tests."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

from lionagi.service.imodel import iModel
from lionagi.session.branch import Branch

from ._endpoint import ScriptedEndpoint
from ._script import ScriptModel
from ._types import RecordedCall

__all__ = ("TestBranch", "scripted_imodel")

# The keywords iModel takes for itself. Every other keyword configures the endpoint, as it
# does when iModel selects an endpoint by name.
_IMODEL_KEYWORDS = frozenset(inspect.signature(iModel.__init__).parameters) - {"self", "kwargs"}


def scripted_imodel(
    script: Any,
    *,
    model: str = "scripted-test",
    **imodel_kwargs: Any,
) -> iModel:
    """Build an iModel wired to a ``ScriptedEndpoint``. ``script`` accepts a path, dict,
    list of response dicts, or ``ScriptModel`` instance.

    The endpoint is built here and handed to ``iModel``, so no endpoint is selected. The
    keywords ``iModel`` takes go to it; ``api_key`` and every other keyword configure the
    endpoint.
    """

    script_obj = ScriptModel.coerce(script)
    model_kwargs = {k: v for k, v in imodel_kwargs.items() if k in _IMODEL_KEYWORDS}
    endpoint_kwargs = {k: v for k, v in imodel_kwargs.items() if k not in _IMODEL_KEYWORDS}
    api_key = model_kwargs.pop("api_key", None)
    if api_key is not None:
        endpoint_kwargs["api_key"] = api_key
    endpoint = ScriptedEndpoint(None, script=script_obj, model=model, **endpoint_kwargs)
    return iModel(provider="scripted", endpoint=endpoint, **model_kwargs)


class TestBranch:
    """Factory + introspection helpers for scripted branches (use the classmethods, don't instantiate)."""

    # ─────────────────────────────── factories ────────────────────────────

    @staticmethod
    def from_script(
        script: ScriptModel | dict | list | str | Path,
        *,
        model: str = "scripted-test",
        name: str | None = "TestBranch",
        user: str | None = "tester",
        tools: Any = None,
        system: Any = None,
        **branch_kwargs: Any,
    ) -> Branch:
        """Build a branch backed by ``script`` (path, dict, list of response dicts, or
        ``ScriptModel``, per ``ScriptModel.coerce``)."""
        chat_model = scripted_imodel(script, model=model)
        return Branch(
            chat_model=chat_model,
            parse_model=chat_model,
            name=name,
            user=user,
            tools=tools,
            system=system,
            **branch_kwargs,
        )

    @staticmethod
    def from_responses(
        responses: list[dict[str, Any]],
        **kwargs: Any,
    ) -> Branch:
        """Shortcut for inline tests — pass a flat list of response dicts."""
        return TestBranch.from_script(ScriptModel.from_responses(responses), **kwargs)

    @staticmethod
    def from_text(
        text: str | list[str],
        **kwargs: Any,
    ) -> Branch:
        """Cheapest fixture: one or more pure-text responses, in order."""
        if isinstance(text, str):
            responses = [{"type": "text", "content": text}]
        else:
            responses = [{"type": "text", "content": t} for t in text]
        return TestBranch.from_responses(responses, **kwargs)

    @staticmethod
    def from_yaml(path: str | Path, **kwargs: Any) -> Branch:
        return TestBranch.from_script(ScriptModel.from_yaml(path), **kwargs)

    @staticmethod
    def from_json(path: str | Path, **kwargs: Any) -> Branch:
        return TestBranch.from_script(ScriptModel.from_json(path), **kwargs)

    # ─────────────────────────────── introspection ────────────────────────

    @staticmethod
    def scripted(branch: Branch) -> ScriptedEndpoint:
        """Return the ``ScriptedEndpoint`` driving this branch; raises ``TypeError`` if
        the branch isn't scripted (defends shared fixtures against real-API leaks)."""
        endpoint = branch.chat_model.endpoint
        if not isinstance(endpoint, ScriptedEndpoint):
            raise TypeError(
                f"branch.chat_model.endpoint is {type(endpoint).__name__}, "
                "not ScriptedEndpoint — was the branch created via TestBranch?"
            )
        return endpoint

    @staticmethod
    def calls(branch: Branch) -> list[RecordedCall]:
        """Recorded API calls so far. Shortcut for ``TestBranch.scripted(branch).calls``."""
        return TestBranch.scripted(branch).calls

    @staticmethod
    def attach_script(branch: Branch, script: Any) -> None:
        """Replace the underlying script in place. Useful when the same branch
        is reused across multiple test steps with different scripts."""
        TestBranch.scripted(branch).attach_script(script)
