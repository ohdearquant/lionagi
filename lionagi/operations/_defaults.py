# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from lionagi.ln import AlcallParams

STANDARD_REMOVED_KWARGS: dict[str, str] = {
    "request_model": "response_format=",
    "operative_model": "response_format=",
    "imodel": "chat_model=",
    "include_token_usage_to_model": "",
    **dict.fromkeys(
        ("stream_persist", "persist_dir", "snapshot_dir"), "Branch(store=), which keeps every run"
    ),
}

_PARSE_CALL = None
_ACTION_CALL = None


def get_default_parse_call() -> AlcallParams:
    global _PARSE_CALL
    if _PARSE_CALL is None:
        # No delay: what is asked again is an answer in the wrong form. A backend waits by itself
        # when its provider is busy.
        _PARSE_CALL = AlcallParams(retry_attempts=3)
    return _PARSE_CALL


def make_parse_param(
    response_format,
    imodel,
    *,
    handle_validation="return_value",
    num_retries: int | None = None,
    fuzzy_kw: dict | None = None,
):
    """Build a ParseParam with standard defaults for structured-output parsing; num_retries/fuzzy_kw customize per-call."""
    from lionagi.ln.fuzzy import FuzzyMatchKeysParams

    from .types import ParseParam

    _alcall = get_default_parse_call()
    if num_retries is not None:
        _alcall = _alcall.with_updates(retry_attempts=num_retries)

    _fmp = FuzzyMatchKeysParams(**fuzzy_kw) if fuzzy_kw else FuzzyMatchKeysParams()

    return ParseParam(
        response_format=response_format,
        fuzzy_match_params=_fmp,
        handle_validation=handle_validation,
        alcall_params=_alcall,
        imodel=imodel,
        imodel_kw={},
    )


def get_default_action_call() -> AlcallParams:
    global _ACTION_CALL
    if _ACTION_CALL is None:
        _ACTION_CALL = AlcallParams(output_dropna=True)
    return _ACTION_CALL
