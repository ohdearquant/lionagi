# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Each deprecated use names the release that removes it, at the caller's line.

The releases come from ``lionagi._deprecation``, so moving a target is one edit there.
"""

import asyncio
import importlib
import json
import logging
import subprocess
import sys
import warnings

import pytest

from lionagi._deprecation import KEPT_USE_REMOVAL_RELEASE, REMOVAL_RELEASE
from lionagi.testing import TestBranch

REMOVED = f"lionagi {REMOVAL_RELEASE}"
KEPT = f"lionagi {KEPT_USE_REMOVAL_RELEASE}"


def _naming(caught, target):
    found = [
        w for w in caught if issubclass(w.category, DeprecationWarning) and target in str(w.message)
    ]
    assert len(found) == 1, [str(w.message) for w in caught]
    return found[0]


def test_the_two_targets_are_distinct_releases():
    assert REMOVAL_RELEASE == "2.0.0"
    assert KEPT_USE_REMOVAL_RELEASE == "2.1.0"


def test_ignored_request_operative_arguments_name_the_removal_release():
    from lionagi.operations.operate.step import Step

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        Step.request_operative(parse_kwargs={"a": 1})

    warning = _naming(caught, REMOVED)
    assert str(warning.message).startswith("parse_kwargs is deprecated, has no effect")
    assert warning.filename == __file__


def test_log_tool_use_names_the_removal_release_at_the_awaiting_line():
    from lionagi.hooks.builtins import log_tool_use

    async def caller():
        await log_tool_use(tool_name="bash", action="run", args={})

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        asyncio.run(caller())

    warning = _naming(caught, REMOVED)
    assert "log_tool_call" in str(warning.message)
    assert warning.filename == __file__


def test_implicit_openai_compatible_fallback_names_the_removal_release():
    pytest.importorskip("lionhub.providers.manifest")  # the registry reads the provider catalog
    from lionagi.service.connections import match_endpoint

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        match_endpoint(
            provider="unregistered-provider", endpoint="chat", base_url="http://127.0.0.1:9/v1"
        )

    assert "openai_compatible=True" in str(_naming(caught, REMOVED).message)


def test_implicit_openai_compatible_fallback_warns_through_branch_connect():
    pytest.importorskip("lionhub.providers.manifest")
    branch = TestBranch.from_text("unused")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        branch.connect(
            provider="unregistered-provider",
            base_url="http://127.0.0.1:9/v1",
            endpoint="chat",
            name="unregistered_tool",
        )

    assert "openai_compatible=True" in str(_naming(caught, REMOVED).message)


@pytest.mark.parametrize(
    ("module", "spelling"),
    [
        ("lionagi", "lionagi.create_message"),
        ("lionagi.protocols.messages", "lionagi.protocols.messages.create_message"),
        (
            "lionagi.protocols.messages.manager",
            "lionagi.protocols.messages.manager.create_message",
        ),
    ],
)
def test_each_create_message_spelling_names_itself_and_the_removal_release(module, spelling):
    create_message = getattr(importlib.import_module(module), "create_message")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        message = create_message(instruction="hello")

    warning = _naming(caught, REMOVED)
    assert str(warning.message).startswith(f"{spelling} is deprecated")
    assert "MessageManager.create_message" in str(warning.message)
    assert warning.filename == __file__
    assert type(message).__name__ == "Instruction"
    assert create_message.__name__ == "create_message"


def test_adapt_legacy_hook_names_the_removal_release():
    from lionagi.protocols.action.gate import adapt_legacy_hook

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        adapt_legacy_hook("policy", lambda *_args: None)

    warning = _naming(caught, REMOVED)
    assert "adapt_tool_hook" in str(warning.message)
    assert warning.filename == __file__


@pytest.mark.parametrize(
    ("method", "kwargs"),
    [
        ("to_df", {"exclude_clone": True}),
        ("to_df", {"exclude_load": True}),
        ("concat_messages", {"exclude_clone": True}),
        ("concat_messages", {"exclude_load": True}),
    ],
)
def test_inert_session_arguments_name_the_removal_release(method, kwargs):
    from lionagi.session.session import Session

    session = Session(default_branch=TestBranch.from_text("unused"))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            getattr(session, method)(**kwargs)
        except Exception:  # the read may refuse an empty Session; the warning comes first
            pass

    assert str(_naming(caught, REMOVED).message).startswith(f"Session.{method}(")


def test_inert_remove_branch_argument_names_the_removal_release():
    from lionagi.session.session import Session

    session = Session(default_branch=TestBranch.from_text("unused"))
    branch = TestBranch.from_text("other")
    session.include_branches(branch)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        session.remove_branch(branch.id, delete=True)

    warning = _naming(caught, REMOVED)
    assert "remove_branch(delete=...)" in str(warning.message)
    assert warning.filename == __file__


def test_bind_db_persistence_without_a_store_names_the_removal_release(caplog):
    from lionagi.session.observer import SessionObserver

    with caplog.at_level(logging.WARNING, logger="lionagi.session.observer"):
        SessionObserver().bind_db_persistence("session-1")

    messages = [r.getMessage() for r in caplog.records if r.name == "lionagi.session.observer"]
    assert len(messages) == 1
    assert f"{REMOVED} rejects a call without one" in messages[0]


@pytest.mark.parametrize(
    "module", ["lionagi.service.connections", "lionagi.service.connections.cli_endpoint"]
)
def test_cli_endpoint_is_kept_through_the_removal_release_and_names_the_next_one(module):
    imported = importlib.import_module(module)
    imported.__dict__.pop("CLIEndpoint", None)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        endpoint = imported.CLIEndpoint

    warning = _naming(caught, KEPT)
    assert REMOVED not in str(warning.message)
    assert "AgenticEndpoint" in str(warning.message)
    assert endpoint.__name__ == "AgenticEndpoint"


@pytest.mark.parametrize("argument", ["system_template", "system_template_context"])
def test_inert_branch_template_arguments_are_kept_and_name_the_next_release(argument):
    from lionagi.session.branch import Branch

    chat_model = TestBranch.from_text("unused").chat_model
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        Branch(chat_model=chat_model, **{argument: "x"})

    warning = _naming(caught, KEPT)
    assert str(warning.message).startswith(f"{argument} is deprecated")
    assert REMOVED not in str(warning.message)


_LNDL_PROBE = """
import json, sys, warnings
warnings.simplefilter("always")
if sys.argv[1] == "destination-first":
    import lionhub.lndl
import lionagi
names = sys.argv[2].split(",")
report = {}
for name in names:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        getattr(lionagi, name)
        getattr(lionagi, name)
    report[name] = [
        [str(w.message), w.filename]
        for w in caught
        if issubclass(w.category, DeprecationWarning)
    ]
print(json.dumps(report))
"""


@pytest.mark.parametrize("order", ["fresh", "destination-first"])
def test_each_root_lndl_name_warns_by_its_own_name_once(order):
    pytest.importorskip("lionhub.lndl")
    import lionagi

    names = sorted(lionagi._LNDL_ROOT_NAMES)
    assert len(names) == 9
    result = subprocess.run(
        [sys.executable, "-c", _LNDL_PROBE, order, ",".join(names)],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    report = json.loads(result.stdout)

    for name in names:
        assert report[name] == [
            [
                f"lionagi.{name} is deprecated and will be removed in {REMOVED}; "
                f"import {name} from lionhub.lndl instead.",
                "<string>",
            ]
        ], name
