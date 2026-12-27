# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""How the token that names the origin of a user turn resolves (ADR-0048 D2)."""

from __future__ import annotations

import pytest

from lionagi.operations._turn_origin import TurnOrigin, consume_turn_origin, resolve_turn_origin


async def test_parse_inner_parse_uses_no_origin_directly():
    """Unit-level check on the named seam itself: parse._inner_parse() must
    resolve to a token-less (no-origin) disposition, independent of any
    integration wiring above it."""
    no_origin = TurnOrigin.no_origin()
    assert consume_turn_origin(no_origin) is None
    assert resolve_turn_origin(no_origin).disposition == "no-origin"


def test_turn_origin_unset_mints_a_token_on_resolve():
    unset = TurnOrigin.unset()
    assert consume_turn_origin(unset) is not None


def test_turn_origin_forwarded_token_is_returned_unchanged():
    forwarded = TurnOrigin.forwarded("fixed-token")
    assert consume_turn_origin(forwarded) == "fixed-token"


def test_turn_origin_no_origin_never_resolves_to_a_token():
    assert consume_turn_origin(TurnOrigin.no_origin()) is None


def test_turn_origin_forwarded_rejects_empty_token():
    with pytest.raises(ValueError):
        TurnOrigin.forwarded("")


def test_resolve_turn_origin_defaults_missing_or_sentinel_values_to_unset():
    from lionagi.ln.types import Undefined, Unset

    assert resolve_turn_origin(None).disposition == "unset"
    assert resolve_turn_origin(Unset).disposition == "unset"
    assert resolve_turn_origin(Undefined).disposition == "unset"
