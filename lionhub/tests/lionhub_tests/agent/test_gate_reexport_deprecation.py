# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The hub's re-export of adapt_legacy_hook warns that lionagi removes it."""

import warnings

from lionagi._deprecation import REMOVAL_RELEASE


def test_hub_spelling_of_adapt_legacy_hook_names_the_removal_release_at_the_caller():
    from lionhub.agent.gate import adapt_legacy_hook

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        adapt_legacy_hook("policy", lambda *_args: None)

    found = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(found) == 1
    assert f"lionagi {REMOVAL_RELEASE}" in str(found[0].message)
    assert "adapt_tool_hook" in str(found[0].message)
    assert found[0].filename == __file__
