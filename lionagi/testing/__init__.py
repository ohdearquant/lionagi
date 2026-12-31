# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Supported public testing surface for lionagi downstream projects.

Register ``lionagi.testing.pytest_plugin`` in your conftest to get the bundled fixtures.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ._branch import TestBranch, scripted_imodel
from ._endpoint import ENV_SCRIPT_PATH
from ._env import (
    DEFAULT_SCRIPTED_MODEL,
    ENV_MODEL,
    ENV_PROVIDER,
    SCRIPTED_PROVIDER,
    is_scripted_provider_active,
    resolve_script_path,
    scripted_env,
    subprocess_env,
)
from ._script import ScriptExhaustedError, ScriptModel
from ._types import (
    ErrorResponse,
    RecordedCall,
    ResponseEntry,
    StreamChunkSpec,
    StreamResponse,
    StructuredResponse,
    TextResponse,
    ToolCallResponse,
    WhenMatcher,
)
from .helpers import (
    AsyncTestHelpers,
    MockElement,
    TestDataHelpers,
    ValidationHelpers,
)
from .loaders import (
    TestDataLoader,
    get_api_response,
    get_conversation,
    get_error_scenario,
    load_test_data,
)

if TYPE_CHECKING:
    from ._endpoint import ScriptedEndpoint
    from ._legacy import (
        IModelKwargCaptor,
        LionAGIMockFactory,
        MockClaudeCode,
        oai_chat_endpoint_config,
    )

__all__ = (
    # Scripted infrastructure
    "ENV_MODEL",
    "ENV_PROVIDER",
    "ENV_SCRIPT_PATH",
    "DEFAULT_SCRIPTED_MODEL",
    "SCRIPTED_PROVIDER",
    "ScriptedEndpoint",
    "ScriptExhaustedError",
    "ScriptModel",
    "TestBranch",
    "is_scripted_provider_active",
    "resolve_script_path",
    "scripted_env",
    "scripted_imodel",
    "subprocess_env",
    # Response entry types
    "ErrorResponse",
    "RecordedCall",
    "ResponseEntry",
    "StreamChunkSpec",
    "StreamResponse",
    "StructuredResponse",
    "TextResponse",
    "ToolCallResponse",
    "WhenMatcher",
    # Legacy
    "LionAGIMockFactory",
    "oai_chat_endpoint_config",
    # Helpers
    "AsyncTestHelpers",
    "IModelKwargCaptor",
    "MockClaudeCode",
    "MockElement",
    "TestDataHelpers",
    "TestDataLoader",
    "ValidationHelpers",
    "get_api_response",
    "get_conversation",
    "get_error_scenario",
    "load_test_data",
)

# Names lionagi 2.0.0 does not have, by the module each is in.
_REMOVED = {
    "IModelKwargCaptor": "_legacy",
    "LionAGIMockFactory": "_legacy",
    "MockClaudeCode": "_legacy",
    "ScriptedEndpoint": "_endpoint",
    "oai_chat_endpoint_config": "_legacy",
}


def __getattr__(name: str) -> Any:
    if name not in _REMOVED:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    from lionagi._removed import warn_removed_name

    warn_removed_name("testing-name", name=name)
    return getattr(import_module(f".{_REMOVED[name]}", __name__), name)


from lionagi._removed import module_leaves  # noqa: E402

module_leaves(__name__)
