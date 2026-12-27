# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``TestBranch`` and ``scripted_imodel``: a Branch and a model whose answers are a script's."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from lionagi.conversation import Branch, iModel

from ._backend import Scripted, ScriptPlayer
from ._env import DEFAULT_SCRIPTED_MODEL, SCRIPTED_PROVIDER
from ._script import ScriptModel
from ._types import RecordedCall

__all__ = ("TestBranch", "scripted_imodel")


def scripted_imodel(
    script: Any,
    *,
    model: str = DEFAULT_SCRIPTED_MODEL,
    **options: Any,
) -> iModel:
    """An iModel that answers from ``script``: a path, a dict, a list of response dicts, or a
    ``ScriptModel``. ``options`` are what ``iModel`` takes, and what it does not take for itself is a
    field of each request, where a test reads it from ``RecordedCall.payload``.
    """
    return iModel(SCRIPTED_PROVIDER, model=model, script=script, **options)


class TestBranch:
    """Factory + introspection helpers for scripted branches (use the classmethods, don't instantiate)."""

    # ─────────────────────────────── factories ────────────────────────────

    @staticmethod
    def from_script(
        script: ScriptModel | dict | list | str | Path,
        *,
        model: str = DEFAULT_SCRIPTED_MODEL,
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
    def scripted(branch: Branch) -> ScriptPlayer:
        """The script this branch's chat model plays; raises ``TypeError`` if the model isn't
        scripted (defends shared fixtures against real-API leaks)."""
        model = branch.chat_model
        backend = getattr(model, "_base", model)
        if not isinstance(backend, Scripted):
            raise TypeError(
                f"branch.chat_model is {model!r}, not a scripted model — was the branch "
                "created via TestBranch?"
            )
        return backend._player

    @staticmethod
    def calls(branch: Branch) -> list[RecordedCall]:
        """Recorded API calls so far. Shortcut for ``TestBranch.scripted(branch).calls``."""
        return TestBranch.scripted(branch).calls

    @staticmethod
    def attach_script(branch: Branch, script: Any) -> None:
        """Replace the underlying script in place. Useful when the same branch
        is reused across multiple test steps with different scripts."""
        TestBranch.scripted(branch).attach_script(script)
