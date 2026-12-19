# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the Antigravity (`agy`) json-object result mapping.

The `agy --output-format json` transport emits one terminal object
(conversation_id, status, response, usage). These tests verify that object is
projected correctly onto a CLISession — response -> result, conversation_id ->
session_id (so it persists to state.db and native --conversation resume works),
usage/turns captured, and non-SUCCESS status flagged as an error.
"""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

import lionhub.agent.child_sandbox as child_sandbox
import lionhub.tools._seatbelt as _seatbelt
from lionagi._provider_errors import (
    ProviderAdapterError,
    ProviderAuthError,
    ProviderTeardownError,
    classify_provider_error,
)
from lionagi._settings import user_settings_path
from lionagi.service.token_budget import lookup_context_window
from lionhub.providers.google.gemini_code import (
    GeminiCodeRequest,
    GeminiSession,
    resolve_agy_model,
    stream_gemini_cli,
)


def _make_request(**kw) -> GeminiCodeRequest:
    kw.setdefault("prompt", "test")
    kw.setdefault("verbose_output", False)
    return GeminiCodeRequest(**kw)


async def _run_objects(
    objects: list[dict], request: GeminiCodeRequest | None = None
) -> GeminiSession:
    """Drive stream_gemini_cli with a mocked agy object stream; return the final session."""

    async def fake_events(_request):
        for obj in objects:
            yield obj

    session = None
    with patch(
        "lionhub.providers.google.gemini_code.stream_gemini_cli_events",
        side_effect=fake_events,
    ):
        async for item in stream_gemini_cli(request or _make_request()):
            if isinstance(item, GeminiSession):
                session = item

    assert session is not None, "stream_gemini_cli did not yield a CLISession"
    return session


def _success_obj(**over) -> dict:
    obj = {
        "conversation_id": "conv-123",
        "status": "SUCCESS",
        "response": "The capital of France is Paris.\n",
        "duration_seconds": 1.5,
        "num_turns": 2,
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "thinking_tokens": 5,
            "total_tokens": 125,
        },
    }
    obj.update(over)
    return obj


@pytest.mark.asyncio
async def test_response_becomes_result_stripped():
    session = await _run_objects([_success_obj()])
    assert session.result == "The capital of France is Paris."
    assert session.is_error is False


@pytest.mark.asyncio
async def test_conversation_id_persisted_as_session_id():
    """conversation_id must land on session.session_id so it reaches state.db and enables resume."""
    session = await _run_objects([_success_obj(conversation_id="abc-789")])
    assert session.session_id == "abc-789", (
        f"agy conversation_id must be stored as session_id; got {session.session_id!r}"
    )


@pytest.mark.asyncio
async def test_usage_and_turns_captured():
    session = await _run_objects([_success_obj()])
    assert session.usage["input_tokens"] == 100
    assert session.usage["output_tokens"] == 20
    assert session.usage["thinking_tokens"] == 5
    assert session.num_turns == 2


@pytest.mark.asyncio
async def test_duration_seconds_becomes_ms():
    session = await _run_objects([_success_obj(duration_seconds=2.0)])
    assert session.duration_ms == 2000


@pytest.mark.asyncio
async def test_non_success_status_flagged_error():
    session = await _run_objects([_success_obj(status="ERROR", response="quota exceeded")])
    assert session.is_error is True
    assert "quota exceeded" in session.result


@pytest.mark.asyncio
async def test_no_object_flagged_error():
    """rc==0 but no parseable json object must not silently look like success."""
    session = await _run_objects([])
    assert session.is_error is True
    assert "no parseable" in session.result.lower()


@pytest.mark.asyncio
async def test_empty_success_response_is_an_error():
    """A SUCCESS carrying no content must not read as a successful empty answer.

    agy can report SUCCESS with an empty response and name no cause. Passing that
    through as a completed-but-empty turn fails open: a caller using this engine
    for a second opinion receives silence stamped success and reads it as assent.
    """
    session = await _run_objects([_success_obj(response="")])
    assert session.is_error is True
    assert session.result


@pytest.mark.asyncio
async def test_empty_success_error_names_the_permission_remedy():
    """The error has to be actionable — the operator needs the remedy, not just a flag."""
    chunks = await _run_chunks([_success_obj(response="")])
    error_chunks = [c for c in chunks if c.type == "error"]
    assert len(error_chunks) == 1
    content = error_chunks[0].content.lower()
    assert "no response content" in content
    assert "permission" in content


@pytest.mark.asyncio
async def test_empty_success_emits_no_text_or_result_chunk():
    """An empty text chunk downstream is exactly what made this look like a real answer."""
    chunks = await _run_chunks([_success_obj(response="")])
    types = [c.type for c in chunks]
    assert "text" not in types
    assert "result" not in types


_SIGN_IN_FAILED = "authentication failed or timed out"


@pytest.mark.asyncio
async def test_a_failed_sign_in_under_the_sandbox_names_the_keychain_setting(monkeypatch):
    """agy reads its sign-in from the macOS keychain, which the sandbox leaves out unless the
    global settings set agy_keychain, so signing in again does not cure the failure: the error is
    one line naming the setting and what it exposes, and it is not retryable."""
    monkeypatch.setattr(_seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})
    chunks = await _run_chunks([_success_obj(status="ERROR", response="", error=_SIGN_IN_FAILED)])
    errors = [c for c in chunks if c.type == "error"]
    assert len(errors) == 1
    content = errors[0].content
    assert content.startswith(f"agy returned status=ERROR: {_SIGN_IN_FAILED}. ")
    assert "\n" not in content
    assert (
        f"`child_sandbox: {{agy_keychain: true}}` in {user_settings_path(check=False)}" in content
    )
    assert "any keychain item whose access list admits that tool" in content
    cause = classify_provider_error(content)
    assert type(cause) is ProviderAuthError
    assert cause.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sandbox", "settings"),
    [(True, {"child_sandbox": {"agy_keychain": True}}), (False, {})],
    ids=["keychain-allowed", "no-sandbox"],
)
async def test_a_failed_sign_in_names_no_setting_when_the_sandbox_is_not_the_cause(
    monkeypatch, sandbox, settings
):
    monkeypatch.setattr(_seatbelt, "seatbelt_available", lambda: sandbox)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: settings)
    chunks = await _run_chunks([_success_obj(status="ERROR", response="", error=_SIGN_IN_FAILED)])
    errors = [c for c in chunks if c.type == "error"]
    assert len(errors) == 1
    assert errors[0].content == f"agy returned status=ERROR: {_SIGN_IN_FAILED}"
    cause = classify_provider_error(errors[0].content)
    assert type(cause) is ProviderAuthError
    assert cause.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "hinted"),
    [({}, True), ({"child_sandbox": {"agy_keychain": True}}, False)],
    ids=["keychain-off", "keychain-allowed"],
)
async def test_the_raised_sign_in_failure_carries_the_same_hint(monkeypatch, settings, hinted):
    """A run reports the error the provider call raises, not the streamed chunk, so the hint
    rides on the raised error as well, and the error stays a sign-in failure either way."""
    from lionhub.providers.google.gemini_code import GeminiCLIEndpoint

    monkeypatch.setattr(_seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: settings)

    async def refusal(_request):
        yield _success_obj(status="ERROR", response="", error=_SIGN_IN_FAILED)

    with patch(
        "lionhub.providers.google.gemini_code.stream_gemini_cli_events", side_effect=refusal
    ):
        with pytest.raises(ProviderAuthError) as info:
            await GeminiCLIEndpoint()._call({"request": _make_request()}, {})
    assert info.value.retryable is False
    text = str(info.value)
    assert text.startswith(_SIGN_IN_FAILED)
    assert ("`child_sandbox: {agy_keychain: true}`" in text) is hinted
    assert "\n" not in text


@pytest.mark.asyncio
async def test_a_deadline_that_ends_the_call_is_a_timeout_not_a_sign_in_failure(monkeypatch):
    """The sign-in hint answers only agy's own refusal. When lionagi's deadline ends the call
    first, under the sandbox with the keychain left out, the call ends in a timeout and nothing
    it raises names the keychain, so a slow turn is never reported as a sign-in to repair."""
    import asyncio

    from lionhub.providers.google.gemini_code import GeminiCLIEndpoint

    monkeypatch.setattr(_seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})
    started = asyncio.Event()

    async def slow_turn(_request):
        started.set()
        await asyncio.sleep(60)
        yield _success_obj()

    with patch(
        "lionhub.providers.google.gemini_code.stream_gemini_cli_events", side_effect=slow_turn
    ):
        with pytest.raises(asyncio.TimeoutError) as info:
            await asyncio.wait_for(
                GeminiCLIEndpoint()._call({"request": _make_request()}, {}), timeout=0.2
            )
    assert started.is_set()
    assert "keychain" not in repr(info.value)
    assert not isinstance(info.value, ProviderAuthError)


@pytest.mark.asyncio
async def test_another_failed_status_does_not_name_the_keychain():
    chunks = await _run_chunks([_success_obj(status="ERROR", response="", error="quota exceeded")])
    errors = [c for c in chunks if c.type == "error"]
    assert len(errors) == 1
    assert "keychain" not in errors[0].content
    assert type(classify_provider_error(errors[0].content)) is ProviderAdapterError


@pytest.mark.asyncio
async def test_error_object_surfaces_its_error_field():
    """agy reports failures in `error` while leaving `response` empty; a bare
    status line drops the only text that says what actually went wrong."""
    chunks = await _run_chunks(
        [
            _success_obj(
                status="ERROR",
                response="",
                error='invalid model selection (--model "gemini-3.9-flash")',
            )
        ]
    )
    error_chunks = [c for c in chunks if c.type == "error"]
    assert len(error_chunks) == 1
    assert "invalid model selection" in error_chunks[0].content


@pytest.mark.asyncio
async def test_session_id_not_clobbered_by_later_null():
    """obj.get('conversation_id') or session.session_id — a later object with no
    conversation_id must not erase a previously captured session id."""
    session = await _run_objects(
        [_success_obj(conversation_id="conv-first"), _success_obj(conversation_id=None)]
    )
    assert session.session_id == "conv-first"


# state.db persistence chunks (system / result) — the channel run.py reads
# session_id and provider usage metadata from during `li agent` streaming.


async def _run_chunks(objects: list[dict], request: GeminiCodeRequest | None = None) -> list:
    """Drive stream_gemini_cli and return every yielded StreamChunk (final CLISession excluded)."""

    async def fake_events(_request):
        for obj in objects:
            yield obj

    chunks = []
    with patch(
        "lionhub.providers.google.gemini_code.stream_gemini_cli_events",
        side_effect=fake_events,
    ):
        async for item in stream_gemini_cli(request or _make_request()):
            if not isinstance(item, GeminiSession):
                chunks.append(item)
    return chunks


@pytest.mark.asyncio
async def test_system_chunk_carries_session_id_and_no_model_agy_did_not_report():
    """The system chunk is where a served model is read from, so it carries
    only a model agy itself reported, never the requested one."""
    request = _make_request(model="gemini-3.8-flash")
    chunks = await _run_chunks([_success_obj()], request)
    system_chunks = [c for c in chunks if c.type == "system"]
    assert len(system_chunks) == 1
    assert system_chunks[0].metadata["session_id"] == "conv-123"
    assert system_chunks[0].metadata["model"] is None
    session = await _run_objects([_success_obj()], request)
    assert session.model is None


@pytest.mark.asyncio
async def test_system_chunk_carries_the_model_agy_reported():
    chunks = await _run_chunks([_success_obj(model="gemini-served-x")])
    system_chunks = [c for c in chunks if c.type == "system"]
    assert system_chunks[0].metadata["model"] == "gemini-served-x"


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", [None, "", "   ", "\n\t", 42, ["gemini-x"], {"name": "x"}])
async def test_a_model_field_that_is_not_a_name_is_not_recorded(reported):
    request = _make_request(model="gemini-3.8-flash")
    chunks = await _run_chunks([_success_obj(model=reported)], request)
    system_chunks = [c for c in chunks if c.type == "system"]
    assert system_chunks[0].metadata["model"] is None
    result_chunks = [c for c in chunks if c.type == "result"]
    assert result_chunks[0].metadata["model"] == resolve_agy_model("gemini-3.8-flash")


@pytest.mark.asyncio
async def test_a_reported_name_is_recorded_without_surrounding_whitespace():
    chunks = await _run_chunks([_success_obj(model="  gemini-served-x\n")])
    system_chunks = [c for c in chunks if c.type == "system"]
    assert system_chunks[0].metadata["model"] == "gemini-served-x"
    session = await _run_objects([_success_obj(model="  gemini-served-x\n")])
    assert session.model == "gemini-served-x"


@pytest.mark.asyncio
async def test_a_model_reported_without_a_conversation_id_is_on_a_system_chunk():
    """The stream and the invoke result name the same model."""
    objects = [_success_obj(conversation_id=None, model="gemini-served-x")]
    chunks = await _run_chunks(objects)
    system_chunks = [c for c in chunks if c.type == "system"]
    assert [c.metadata["model"] for c in system_chunks] == ["gemini-served-x"]
    assert system_chunks[0].metadata["session_id"] is None
    session = await _run_objects(objects)
    assert session.model == "gemini-served-x"


@pytest.mark.asyncio
async def test_an_object_that_names_no_model_keeps_the_last_one_reported():
    objects = [_success_obj(model="gemini-A"), _success_obj()]
    chunks = await _run_chunks(objects)
    system_chunks = [c for c in chunks if c.type == "system"]
    assert [c.metadata["model"] for c in system_chunks] == ["gemini-A", "gemini-A"]
    session = await _run_objects(objects)
    assert session.model == "gemini-A"


@pytest.mark.asyncio
async def test_a_failed_turn_names_no_model():
    """The model a failed turn names produced no output, so it is not read as served."""
    objects = [_success_obj(status="FAILED", model="gemini-failed-x", error="quota")]
    chunks = await _run_chunks(objects)
    system_chunks = [c for c in chunks if c.type == "system"]
    assert system_chunks[0].metadata["session_id"] == "conv-123"
    assert system_chunks[0].metadata["model"] is None
    assert [c.type for c in chunks].count("error") == 1
    session = await _run_objects(objects)
    assert session.model is None


@pytest.mark.asyncio
async def test_a_failed_turn_clears_the_model_an_earlier_turn_reported():
    objects = [
        _success_obj(model="gemini-A"),
        _success_obj(status="FAILED", model="gemini-failed-x", error="quota"),
    ]
    chunks = await _run_chunks(objects)
    system_chunks = [c for c in chunks if c.type == "system"]
    assert [c.metadata["model"] for c in system_chunks] == ["gemini-A", None]
    session = await _run_objects(objects)
    assert session.is_error
    assert session.model is None


@pytest.mark.asyncio
async def test_result_record_keeps_the_requested_model_when_agy_reports_none():
    """The run record read from the result chunk still names a model; result
    chunks are never read as the served model."""
    request = _make_request(model="gemini-3.8-flash")
    chunks = await _run_chunks([_success_obj()], request)
    result_chunks = [c for c in chunks if c.type == "result"]
    assert result_chunks[0].metadata["model"] == resolve_agy_model("gemini-3.8-flash")


@pytest.mark.asyncio
async def test_result_chunk_carries_usage_turns_duration():
    chunks = await _run_chunks([_success_obj()])
    result_chunks = [c for c in chunks if c.type == "result"]
    assert len(result_chunks) == 1
    meta = result_chunks[0].metadata
    assert meta["conversation_id"] == "conv-123"
    assert meta["status"] == "SUCCESS"
    assert meta["usage"]["input_tokens"] == 100
    assert meta["num_turns"] == 2
    assert meta["duration_ms"] == 1500


@pytest.mark.asyncio
async def test_system_chunk_precedes_result_and_text_chunks():
    chunks = await _run_chunks([_success_obj()])
    types = [c.type for c in chunks]
    assert types.index("system") < types.index("text") < types.index("result")


@pytest.mark.asyncio
async def test_system_chunk_emitted_on_error_but_no_result_chunk():
    """A failed turn can still report a live conversation id — capture it — but
    a result chunk (usage/turns) only makes sense for a completed turn."""
    chunks = await _run_chunks(
        [_success_obj(status="ERROR", response="quota exceeded", conversation_id="conv-err")]
    )
    types = [c.type for c in chunks]
    assert "system" in types
    assert "result" not in types
    system_chunks = [c for c in chunks if c.type == "system"]
    assert system_chunks[0].metadata["session_id"] == "conv-err"


@pytest.mark.asyncio
async def test_no_system_chunk_when_no_session_id():
    chunks = await _run_chunks([_success_obj(conversation_id=None)])
    assert "system" not in [c.type for c in chunks]


@pytest.mark.asyncio
async def test_error_chunk_leads_with_status_not_response():
    """The error chunk must not impersonate the response: a degraded
    termination can carry a complete final message in ``response``, and
    surfacing that text bare as the error inverts success into failure."""
    chunks = await _run_chunks(
        [_success_obj(status="TIMEOUT", response="the complete final answer")]
    )
    error_chunks = [c for c in chunks if c.type == "error"]
    assert len(error_chunks) == 1
    assert error_chunks[0].content.startswith("agy returned status=TIMEOUT")
    # bounded detail retained so quota/auth patterns still classify
    assert "the complete final answer" in error_chunks[0].content


@pytest.mark.asyncio
async def test_error_chunk_without_response_names_status():
    chunks = await _run_chunks([_success_obj(status="FAILURE", response="")])
    error_chunks = [c for c in chunks if c.type == "error"]
    assert len(error_chunks) == 1
    assert error_chunks[0].content == "agy returned status=FAILURE"


@pytest.mark.asyncio
async def test_loop_closed_during_teardown_preserves_text_and_is_retryable():
    async def events_then_teardown_failure(_request):
        yield _success_obj(response="completed review")
        raise RuntimeError("Event loop is closed")

    yielded = []
    with patch(
        "lionhub.providers.google.gemini_code.stream_gemini_cli_events",
        side_effect=events_then_teardown_failure,
    ):
        async for item in stream_gemini_cli(_make_request()):
            yielded.append(item)

    text_chunks = [item for item in yielded if getattr(item, "type", None) == "text"]
    error_chunks = [item for item in yielded if getattr(item, "type", None) == "error"]
    session = next(item for item in yielded if isinstance(item, GeminiSession))

    assert [chunk.content for chunk in text_chunks] == ["completed review"]
    assert session.result == "completed review"
    assert session.is_error is True
    assert len(error_chunks) == 1
    assert yielded.index(text_chunks[0]) < yielded.index(error_chunks[0])
    error = classify_provider_error(error_chunks[0].content)
    assert isinstance(error, ProviderTeardownError)
    assert error.retryable is True


@pytest.mark.asyncio
async def test_a_teardown_failure_after_a_reported_model_clears_it():
    async def events_then_teardown_failure(_request):
        yield _success_obj(model="gemini-A")
        raise RuntimeError("Event loop is closed")

    with patch(
        "lionhub.providers.google.gemini_code.stream_gemini_cli_events",
        side_effect=events_then_teardown_failure,
    ):
        yielded = [item async for item in stream_gemini_cli(_make_request())]

    session = next(item for item in yielded if isinstance(item, GeminiSession))
    assert session.is_error is True
    assert session.model is None


@pytest.mark.asyncio
async def test_loop_closed_before_output_emits_one_retryable_error():
    async def teardown_failure(_request):
        raise RuntimeError("Event loop is closed")
        yield

    yielded = []
    with patch(
        "lionhub.providers.google.gemini_code.stream_gemini_cli_events",
        side_effect=teardown_failure,
    ):
        async for item in stream_gemini_cli(_make_request()):
            yielded.append(item)

    assert [getattr(item, "type", None) for item in yielded] == ["error", None]
    error = classify_provider_error(yielded[0].content)
    assert isinstance(error, ProviderTeardownError)
    assert error.retryable is True
    assert isinstance(yielded[1], GeminiSession)
    assert yielded[1].is_error is True


@pytest.mark.asyncio
async def test_unrelated_runtime_error_is_not_reclassified_as_teardown():
    async def failing_events(_request):
        raise RuntimeError("parser invariant failed")
        yield

    with (
        patch(
            "lionhub.providers.google.gemini_code.stream_gemini_cli_events",
            side_effect=failing_events,
        ),
        pytest.raises(RuntimeError, match="parser invariant failed"),
    ):
        async for _ in stream_gemini_cli(_make_request()):
            pass


@pytest.mark.asyncio
async def test_on_text_and_on_final_fire():
    texts: list[str] = []
    finals: list[GeminiSession] = []

    async def fake_events(_request):
        yield _success_obj(response="hello world")

    with patch(
        "lionhub.providers.google.gemini_code.stream_gemini_cli_events",
        side_effect=fake_events,
    ):
        async for _ in stream_gemini_cli(
            _make_request(),
            on_text=lambda t: texts.append(t),
            on_final=lambda s: finals.append(s),
        ):
            pass

    assert texts == ["hello world"]
    assert len(finals) == 1
    assert finals[0].result == "hello world"


@pytest.mark.asyncio
async def test_on_text_loop_closed_error_propagates():
    async def fake_events(_request):
        yield _success_obj(response="hello world")

    def failing_callback(_text):
        raise RuntimeError("Event loop is closed")

    with (
        patch(
            "lionhub.providers.google.gemini_code.stream_gemini_cli_events",
            side_effect=fake_events,
        ),
        pytest.raises(RuntimeError, match="Event loop is closed"),
    ):
        async for _ in stream_gemini_cli(
            _make_request(),
            on_text=failing_callback,
        ):
            pass


@pytest.mark.parametrize(
    "spec,expected",
    [
        ("flash", "Gemini 3.8 Flash (Medium)"),
        ("pro", "Gemini 3.1 Pro (High)"),
        ("gemini-pro", "Gemini 3.1 Pro (High)"),
        ("Gemini 3.5 Flash (High)", "Gemini 3.5 Flash (High)"),
        (None, "Gemini 4 Argon (High)"),
        ("gemini-4-argon", "Gemini 4 Argon (High)"),
        ("gemini-4", "Gemini 4 Argon (High)"),
        ("gemini-4-argon-low", "Gemini 4 Argon (Low)"),
        ("gemini-4-argon-medium", "Gemini 4 Argon (Medium)"),
        ("Gemini 4 Argon (Low)", "Gemini 4 Argon (Low)"),
        ("argon", "Gemini 4 Argon (High)"),
        ("ARGON", "Gemini 4 Argon (High)"),
        ("argon-low", "Gemini 4 Argon (Low)"),
        ("argon-medium", "Gemini 4 Argon (Medium)"),
        ("argon-high", "Gemini 4 Argon (High)"),
        ("  Gemini-4-Argon-High ", "Gemini 4 Argon (High)"),
        ("gemini-4-low", "Gemini 4 Argon (Low)"),
        ("gemini-3.8-flash", "Gemini 3.8 Flash (Medium)"),
        ("gemini-3.8-flash-low", "Gemini 3.8 Flash (Low)"),
        ("gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"),
        ("gemini-3.6-flash", "Gemini 3.6 Flash (High)"),
        ("gemini-3.6", "Gemini 3.6 Flash (High)"),
        ("gemini-3.6-flash-medium", "Gemini 3.6 Flash (Medium)"),
        ("Gemini 3.6 Flash (Low)", "Gemini 3.6 Flash (Low)"),
    ],
)
def test_resolve_agy_model(spec, expected):
    assert resolve_agy_model(spec) == expected


@pytest.mark.parametrize(
    "name",
    [
        # a retired id is not turned into a newer model
        "gemini-3-flash-preview",
        "gemini-3-pro-preview",
        "gemini-2.5-flash",
        "gemini-1.5-pro",
        # a release qualifier is not dropped to reach the released model
        "gemini-4-argon-preview",
        "gemini-3.8-flash-preview",
        "gemini-3.6-flash-preview",
        # other spellings, separators and tier words are not read as a short name
        "gemini-argon-high",
        "argon high",
        "Argon High",
        "argon-max",
        "argon-4-high",
        "argon_high",
        "argon-xhigh",
        "Gemini 4 Argon",
        "gemini-v4",
        "gemini-14-argon",
        "argon-highlights",
        "argon-maxim",
        "argon-allow",
        "argon-lowrider",
        "argon-lowé",
        "argonélow",
        "gemini-highé",
        "argon-low-é",
        "argon-low2",
        "argon-low²",
        "argon-loẃ",
        "argon-loẃ",
        "gemini-flash-lowest",
        "gemini-3.8-flash-maximum",
        "gemini-allow-high",
        "gemini-pro-highlights",
        "gemini-3.8-flash-argon",
        "gemini-argon-3.8-flash",
        "gemini-3.6-flash-argon",
        "gemini-3.5-flash-argon",
        "gemini-argon-2.5-flash",
        "gemini-4.5-argon",
        "gemini-3.5.1-flash-argon",
        "gemini-1.5.2-argon",
        "gemini-4-flash-3.5.1",
        "gemini-4-flash-3.5.",
        "argon 3.5.",
        "gemini-argon-pro",
        "gemini-3.8-flash-pro-argon",
        "gemini-4-preview-2026.10",
        "gemini-4-preview-100.5",
        "gemini-4k-flash",
        "gemini-4-flash",
        "gemini-v4-flash",
        "gemini-4-flash-2026.10",
        "gemini-4-flash-100.5",
        "gemini-4-xenon-high",
        "gemini-4-argon-neon",
        "gemini4²",
        "gemini-3.8-flash-4",
        "gemini-3.6-flash-4",
        "gemini-3.5-flash-4",
        "gemini-3.1-flash-4",
        "gemini-4.0-flash",
        "gemini-4.5-flash",
        "gemini-4.x-flash",
        "gemini-14-flash",
        "gemini-40-flash",
        "gemini-4.",
        "gemini-4-preview.",
        "gemini-4.-preview",
        "gemini-4-flash.",
        "gemini-4.-flash",
        "gemini-4.é",
        "gemini-4.²",
        "gemini-13.6-flash",
        "gemini-3.60-flash",
        "gemini-1.3.8-flash",
        "gemini-2.3.6-flash",
        "2.3.6-argon",
        "gemini-2026.3.8-argon",
        "gemini-4-flash.3.5",
        "argon.3.5",
        "gemini-4-flash.3.8",
        "gemini-4-flash.3.6-x",
        "argon-7b",
        "neon-7b",
        "carbon-7b",
        "hydrogen-7b",
    ],
)
def test_unlisted_versions_qualifiers_and_families_are_literal(name):
    assert resolve_agy_model(name) == name
    assert resolve_agy_model(name, effort="high") == name


# Model resolution — effort folding (agy has no effort flag/kwarg; effort is
# expressed only as the Low/Medium/High suffix on --model)


@pytest.mark.parametrize(
    "spec,effort,expected",
    [
        # lionagi effort clamps onto agy's Low/Medium/High tier for flash.
        ("gemini-3.5-flash", "low", "Gemini 3.5 Flash (Low)"),
        ("gemini-3.5-flash", "medium", "Gemini 3.5 Flash (Medium)"),
        ("gemini-3.5-flash", "high", "Gemini 3.5 Flash (High)"),
        # xhigh/max both clamp to High — agy has no tier above High.
        ("gemini-3.5-flash", "xhigh", "Gemini 3.5 Flash (High)"),
        ("gemini-3.5-flash", "max", "Gemini 3.5 Flash (High)"),
        # none/minimal both clamp to Low.
        ("gemini-3.5-flash", "none", "Gemini 3.5 Flash (Low)"),
        ("gemini-3.5-flash", "minimal", "Gemini 3.5 Flash (Low)"),
        # Gemini 3.1 Pro has no Medium tier — medium (and anything clamping to
        # Medium) bumps to High; Low and High pass through unchanged.
        ("gemini-3.1-pro", "low", "Gemini 3.1 Pro (Low)"),
        ("gemini-3.1-pro", "medium", "Gemini 3.1 Pro (High)"),
        ("gemini-3.1-pro", "high", "Gemini 3.1 Pro (High)"),
        ("gemini-3.1-pro", "max", "Gemini 3.1 Pro (High)"),
        # An exact (...)-qualified model is already a concrete agy display
        # name — it wins over effort rather than being reinterpreted.
        ("Gemini 3.5 Flash (Low)", "high", "Gemini 3.5 Flash (Low)"),
        ("Gemini 3.1 Pro (Low)", "high", "Gemini 3.1 Pro (Low)"),
        # No effort given: family default from _MODEL_ALIASES, unaffected.
        ("gemini-3.5-flash", None, "Gemini 3.5 Flash (Medium)"),
        ("gemini-3.1-pro", None, "Gemini 3.1 Pro (High)"),
        # gemini-3.6-flash: effort folds onto the 3.6 family (not a 3.5
        # downgrade); bare default is High per the alias.
        ("gemini-3.6-flash", "low", "Gemini 3.6 Flash (Low)"),
        ("gemini-3.6-flash", "high", "Gemini 3.6 Flash (High)"),
        ("gemini-3.6-flash", "xhigh", "Gemini 3.6 Flash (High)"),
        ("gemini-3.6-flash", None, "Gemini 3.6 Flash (High)"),
        # Gemini 4 Argon: effort folds onto its three tiers, whatever tier the
        # id or alias carried.
        ("gemini-4-argon", "minimal", "Gemini 4 Argon (Low)"),
        ("gemini-4-argon", "medium", "Gemini 4 Argon (Medium)"),
        ("gemini-4-argon", "max", "Gemini 4 Argon (High)"),
        ("gemini-4-argon-high", "low", "Gemini 4 Argon (Low)"),
        ("argon", "medium", "Gemini 4 Argon (Medium)"),
        ("gemini-4", "xhigh", "Gemini 4 Argon (High)"),
        ("gemini-argon-preview", "low", "gemini-argon-preview"),
        ("argon high", "low", "argon high"),
        ("argon 4", "high", "argon 4"),
        ("argon-high", "low", "Gemini 4 Argon (Low)"),
        ("argon-3.5", "high", "argon-3.5"),
        ("Gemini 4 Argon (Low)", "high", "Gemini 4 Argon (Low)"),
        # an effort is matched as a lowercase word, and a blank one is no effort
        ("gemini-4-argon", "High", "Gemini 4 Argon (High)"),
        ("gemini-4-argon", " low ", "Gemini 4 Argon (Low)"),
        ("gemini-4-argon", "", "Gemini 4 Argon (High)"),
        ("gemini-4-argon", "  ", "Gemini 4 Argon (High)"),
        ("gemini-3.8-flash", "LOW", "Gemini 3.8 Flash (Low)"),
    ],
)
def test_resolve_agy_model_effort_folding(spec, effort, expected):
    assert resolve_agy_model(spec, effort=effort) == expected


@pytest.mark.parametrize("effort", [0, 1.5, ["high"], {"high": 1}])
@pytest.mark.parametrize(
    "spec,expected",
    [
        # each name's own tier differs from the one an unknown effort clamps to (Medium,
        # or High on Pro)
        ("argon-high", "Gemini 4 Argon (High)"),
        ("gemini-4-argon-low", "Gemini 4 Argon (Low)"),
        ("gemini-4-argon", "Gemini 4 Argon (High)"),
        ("gemini-3.6-flash", "Gemini 3.6 Flash (High)"),
        ("Gemini 4 Argon (Low)", "Gemini 4 Argon (Low)"),
        ("gemini-argon-pro", "gemini-argon-pro"),
    ],
)
def test_resolve_agy_model_ignores_an_effort_that_is_not_a_string(spec, expected, effort):
    assert resolve_agy_model(spec, effort=effort) == expected
    assert resolve_agy_model(spec, effort=effort, reapply_effort=True) == expected


def test_resolve_agy_model_effort_ignored_for_cross_family_alias():
    """Claude/GPT-OSS routed through agy have no Low/Medium/High tiers —
    effort is accepted but has no suffix to fold into."""
    assert resolve_agy_model("opus", effort="high") == "Claude Opus 4.6 (Thinking)"


def test_resolve_agy_model_36_flash_defaults_high_never_downgrades():
    """gemini-3.6-flash defaults to the High tier: gemini bakes effort into the
    model id, so a bare 3.6 spec must land on the High variant, and no 3.6 spec
    may ever silently resolve to a 3.5 name."""
    assert resolve_agy_model("gemini-3.6-flash") == "Gemini 3.6 Flash (High)"
    # every listed 3.6 name stays on the 3.6 family
    for spec in ("gemini-3.6-flash", "gemini-3.6", "gemini-3.6-flash-medium"):
        got = resolve_agy_model(spec)
        assert got.startswith("Gemini 3.6 Flash"), (spec, got)
    # explicit effort folds onto the 3.6 family, not a 3.5 downgrade
    assert resolve_agy_model("gemini-3.6-flash", effort="low") == "Gemini 3.6 Flash (Low)"
    # a number that merely contains "3.6" is NOT version 3.6 — no false upgrade
    for spec in ("gemini-13.6-flash", "gemini-3.60-flash"):
        assert not resolve_agy_model(spec).startswith("Gemini 3.6 Flash"), spec


def test_resolve_agy_model_4_argon_is_the_default_and_stays_on_family():
    assert resolve_agy_model(None) == "Gemini 4 Argon (High)"
    assert resolve_agy_model("gemini-4-argon", effort="low") == "Gemini 4 Argon (Low)"
    for spec in ("gemini-4-argon", "gemini-4", "gemini-4-argon-medium"):
        assert resolve_agy_model(spec).startswith("Gemini 4 Argon"), spec
    for spec in ("gemini-14-flash", "gemini-4.5-flash"):
        assert not resolve_agy_model(spec).startswith("Gemini 4 Argon"), spec


@pytest.mark.parametrize(
    "spec,effort,expected",
    [
        # Each family's ids resolve to that family; a bare id is the High tier.
        ("gemini-4-neon", None, "Gemini Neon (High)"),
        ("gemini-4-neon-low", None, "Gemini Neon (Low)"),
        ("gemini-4-neon-medium", None, "Gemini Neon (Medium)"),
        ("gemini-4-neon-high", None, "Gemini Neon (High)"),
        ("gemini-4-neon-xhigh", None, "Gemini Neon (XHigh)"),
        ("neon", None, "Gemini Neon (High)"),
        ("gemini-4-carbon", None, "Gemini Carbon (High)"),
        ("gemini-4-carbon-low", None, "Gemini Carbon (Low)"),
        ("gemini-4-hydrogen", None, "Gemini Hydrogen (High)"),
        ("gemini-4-hydrogen-xhigh", None, "Gemini Hydrogen (XHigh)"),
        # Carbon has no XHigh tier, so it has no xhigh id either: the name is sent
        # as written, for agy to refuse.
        ("gemini-4-carbon-xhigh", None, "gemini-4-carbon-xhigh"),
        # xhigh, max and ultra take XHigh where the family has it, and High elsewhere.
        ("gemini-4-neon", "xhigh", "Gemini Neon (XHigh)"),
        ("gemini-4-neon", "max", "Gemini Neon (XHigh)"),
        ("gemini-4-neon", "ultra", "Gemini Neon (XHigh)"),
        ("gemini-4-hydrogen-low", "xhigh", "Gemini Hydrogen (XHigh)"),
        ("gemini-4-carbon", "xhigh", "Gemini Carbon (High)"),
        ("gemini-4-argon", "xhigh", "Gemini 4 Argon (High)"),
        ("gemini-4-neon-xhigh", "low", "Gemini Neon (Low)"),
        ("gemini-4-neon", "medium", "Gemini Neon (Medium)"),
        # Other spellings, qualifiers and tier words are sent as written.
        ("neon xhigh", None, "neon xhigh"),
        ("neon-max", None, "neon-max"),
        ("gemini-4-neon-preview", None, "gemini-4-neon-preview"),
        ("gemini-neon-preview", "high", "gemini-neon-preview"),
        ("argon-xhigh", None, "argon-xhigh"),
        # A Gemini 4 name for a family this table does not list goes to agy as given,
        # with or without an effort.
        ("gemini-4-xenon", None, "gemini-4-xenon"),
        ("gemini-4-xenon", "high", "gemini-4-xenon"),
        ("gemini-4-flash", "low", "gemini-4-flash"),
        # Neon, Carbon and Hydrogen are named by whole words only: a longer word that
        # contains one names no family, so these resolve as they did before the families.
        ("carbonite-7b", None, "carbonite-7b"),
        ("carbonite-7b", "high", "carbonite-7b"),
        ("neonate", None, "neonate"),
        ("gemini-4-neonate", None, "gemini-4-neonate"),
        ("hydrogenated-flash", None, "hydrogenated-flash"),
        ("gemini-4-neon_high", None, "gemini-4-neon_high"),
        ("Gemini-4-NEON xhigh", None, "Gemini-4-NEON xhigh"),
        ("Gemini-4-NEON-xhigh", None, "Gemini Neon (XHigh)"),
    ],
)
def test_resolve_agy_model_gemini_4_families(spec, effort, expected):
    assert resolve_agy_model(spec, effort=effort) == expected


@pytest.mark.parametrize(
    "model,effort,expected",
    [
        ("Gemini Neon (High)", "xhigh", "Gemini Neon (XHigh)"),
        ("Gemini Neon (XHigh)", "medium", "Gemini Neon (Medium)"),
        ("Gemini Hydrogen (Low)", "max", "Gemini Hydrogen (XHigh)"),
        ("Gemini Carbon (Low)", "xhigh", "Gemini Carbon (High)"),
    ],
)
def test_resolve_agy_model_reapplies_effort_onto_each_gemini_4_family(model, effort, expected):
    assert resolve_agy_model(model, effort=effort, reapply_effort=True) == expected


@pytest.mark.parametrize(
    "spec,effort,expected",
    [
        # agy serves Helium under ids without the 4: gemini-helium-<tier>.
        ("gemini-helium", None, "Gemini Helium (High)"),
        ("gemini-helium-low", None, "Gemini Helium (Low)"),
        ("gemini-helium-xhigh", None, "Gemini Helium (XHigh)"),
        ("helium", "xhigh", "Gemini Helium (XHigh)"),
        ("gemini-4-helium", None, "gemini-4-helium"),
    ],
)
def test_resolve_agy_model_helium(spec, effort, expected):
    assert resolve_agy_model(spec, effort=effort) == expected


@pytest.mark.parametrize(
    "model,effort,reapply,expected",
    [
        # A display name under a family's former name, as a run recorded it before
        # agy renamed the family, is sent under the current name at the same tier.
        ("Gemini 4 Neon (High)", None, False, "Gemini Neon (High)"),
        ("Gemini 4 Carbon (Low)", None, False, "Gemini Carbon (Low)"),
        ("Gemini 4 Hydrogen (XHigh)", None, False, "Gemini Hydrogen (XHigh)"),
        ("Gemini 4 Neon (High)", "low", True, "Gemini Neon (Low)"),
        ("Gemini 4 Neon (High)", "low", False, "Gemini Neon (High)"),
        # A tier the family does not have names no model of it: sent as written.
        ("Gemini 4 Carbon (XHigh)", None, False, "Gemini 4 Carbon (XHigh)"),
        ("Gemini 4 Neon", None, False, "Gemini 4 Neon"),
    ],
)
def test_a_former_family_name_is_sent_under_the_current_one(model, effort, reapply, expected):
    assert resolve_agy_model(model, effort=effort, reapply_effort=reapply) == expected


@pytest.mark.parametrize(
    "spec",
    ["gemini-4-argon", "gemini-4", "argon", "Gemini 4 Argon (High)", "Gemini 4 Argon (Low)"],
)
def test_an_argon_name_has_the_argon_context_window(spec):
    assert lookup_context_window(spec, "gemini_code") == 1_048_576


_GEMINI_4_DISPLAY_NAMES = sorted(
    resolve_agy_model(f"gemini-4-{family}-{tier}")
    for family, tiers in (
        ("argon", ("low", "medium", "high")),
        ("neon", ("low", "medium", "high", "xhigh")),
        ("carbon", ("low", "medium", "high")),
        ("hydrogen", ("low", "medium", "high", "xhigh")),
    )
    for tier in tiers
)


def test_the_display_names_cover_every_gemini_4_tier():
    assert len(set(_GEMINI_4_DISPLAY_NAMES)) == 14
    assert "Gemini Neon (XHigh)" in _GEMINI_4_DISPLAY_NAMES
    assert "Gemini Hydrogen (XHigh)" in _GEMINI_4_DISPLAY_NAMES


@pytest.mark.parametrize(
    "name",
    [
        *sorted(set(_GEMINI_4_DISPLAY_NAMES)),
        "gemini-4-neon",
        "gemini-4-carbon",
        "gemini-4-hydrogen",
    ],
)
def test_every_gemini_4_name_reads_its_family_window(name):
    assert lookup_context_window(name, "gemini_code") == 1_048_576


@pytest.mark.parametrize("name", ["neon-7b", "carbon-7b", "hydrogen-7b"])
def test_a_family_word_in_another_name_reads_no_gemini_window(name):
    assert lookup_context_window(name) == 128_000


def test_resolve_agy_model_38_flash_defaults_medium_and_stays_on_family():
    assert resolve_agy_model("flash") == "Gemini 3.8 Flash (Medium)"
    assert resolve_agy_model("gemini-3.8-flash") == "Gemini 3.8 Flash (Medium)"
    assert resolve_agy_model("gemini-3.8-flash", effort="high") == "Gemini 3.8 Flash (High)"
    for spec in ("gemini-3.8-flash", "gemini-3.8-flash-low"):
        assert resolve_agy_model(spec).startswith("Gemini 3.8 Flash"), spec
    for spec in ("gemini-13.8-flash", "gemini-3.80-flash"):
        assert not resolve_agy_model(spec).startswith("Gemini 3.8 Flash"), spec


# Model resolution — reapply_effort (li agent -r --effort re-applying effort
# to an already-resolved persisted model)


@pytest.mark.parametrize(
    "spec,effort,expected",
    [
        ("Gemini 3.5 Flash (Low)", "high", "Gemini 3.5 Flash (High)"),
        ("Gemini 3.5 Flash (High)", "low", "Gemini 3.5 Flash (Low)"),
        ("Gemini 3.1 Pro (Low)", "high", "Gemini 3.1 Pro (High)"),
        # medium clamps to High for the Pro family, same as fresh resolution.
        ("Gemini 3.1 Pro (Low)", "medium", "Gemini 3.1 Pro (High)"),
        # reapply on a persisted 3.6 model stays on the 3.6 family.
        ("Gemini 3.6 Flash (Low)", "high", "Gemini 3.6 Flash (High)"),
        ("Gemini 3.6 Flash (High)", "low", "Gemini 3.6 Flash (Low)"),
        ("Gemini 4 Argon (High)", "low", "Gemini 4 Argon (Low)"),
        ("Gemini 4 Argon (Low)", "max", "Gemini 4 Argon (High)"),
        ("Gemini 4 Argon (Low)", "High", "Gemini 4 Argon (High)"),
        ("Gemini 4 Argon (Low)", "", "Gemini 4 Argon (Low)"),
    ],
)
def test_resolve_agy_model_reapply_effort_overrides_persisted_suffix(spec, effort, expected):
    assert resolve_agy_model(spec, effort=effort, reapply_effort=True) == expected


def test_resolve_agy_model_reapply_effort_default_false_preserves_pin():
    """Without reapply_effort, an exact qualified model still wins over effort
    (unchanged default — this is the semantics for a caller-typed pin)."""
    assert resolve_agy_model("Gemini 3.5 Flash (Low)", effort="high") == "Gemini 3.5 Flash (Low)"


def test_resolve_agy_model_reapply_effort_no_new_effort_keeps_persisted():
    """reapply_effort=True with no new effort given must not touch the
    persisted model (nothing to reapply)."""
    assert (
        resolve_agy_model("Gemini 3.5 Flash (Low)", effort=None, reapply_effort=True)
        == "Gemini 3.5 Flash (Low)"
    )


def test_resolve_agy_model_reapply_effort_ignored_for_cross_family_alias():
    """Cross-family agy models (Claude/GPT-OSS) have no effort tier to
    reapply — reapply_effort has nothing to do and the model passes through."""
    assert (
        resolve_agy_model("Claude Opus 4.6 (Thinking)", effort="high", reapply_effort=True)
        == "Claude Opus 4.6 (Thinking)"
    )


@pytest.mark.parametrize(
    "name",
    [
        "gemini-5-foo",
        "gemini-5-pro",
        "Gemini 5 Foo (XHigh)",
        "custom-provider-7-flash",
        "gemini-4-carbon-unlisted",
        "  gemini-10-flash  ",
    ],
)
@pytest.mark.parametrize("effort", [None, "high"])
def test_unknown_model_names_are_passed_to_agy_verbatim(name, effort):
    assert resolve_agy_model(name, effort=effort) == name
    assert resolve_agy_model(name, effort=effort, reapply_effort=True) == name


def test_custom_effort_suffix_survives_profile_parsing_and_command_construction():
    from lionhub.providers.model_spec import parse_model_spec

    name = "gemini-5-custom-high"
    parsed = parse_model_spec(f"gemini_code/{name}")
    assert parsed.model == f"gemini_code/{name}" and parsed.effort is None
    argv = _make_request(model=parsed.model.split("/", 1)[1])._cmd_args(native_sandbox=True)
    assert argv[argv.index("--model") + 1] == name


@pytest.mark.asyncio
async def test_account_quota_from_cli_event_reaches_the_provider_call():
    from lionagi._provider_errors import ProviderQuotaExhaustedError
    from lionhub.providers.google.gemini_code import GeminiCLIEndpoint

    async def refusal(_request):
        yield {"status": "ERROR", "error": "Individual quota reached. Resets in 1h2m3s."}

    with patch(
        "lionhub.providers.google.gemini_code.stream_gemini_cli_events", side_effect=refusal
    ):
        with pytest.raises(ProviderQuotaExhaustedError) as info:
            await GeminiCLIEndpoint()._call({"request": _make_request()}, {})
    assert info.value.retry_after_seconds == 3723 and info.value.retryable is False


def test_every_short_name_in_models_yaml_resolves_to_its_display_name():
    from lionhub.providers.google._agy_models import _AGY_DATA

    aliases = _AGY_DATA.string_map("aliases")
    assert aliases
    for name, display in aliases.items():
        assert resolve_agy_model(name) == display, name
        assert resolve_agy_model(f"  {name.upper()} ") == display, name


def test_a_family_added_to_the_data_resolves_without_a_code_change(monkeypatch):
    import lionhub.providers.google._agy_models as agy
    from lionhub.providers._model_data import ProviderModels

    data = ProviderModels(
        {
            "families": {"Gemini 5 Krypton": ["Low", "High"]},
            "aliases": {"krypton": "Gemini 5 Krypton (High)"},
        },
        "models.yaml.gemini_code",
    )
    monkeypatch.setattr(agy, "_AGY_DATA", data)
    monkeypatch.setattr(agy, "_FAMILY_TIERS", agy._agy_families())
    monkeypatch.setattr(
        agy, "_AGY_MODELS", frozenset({"Gemini 5 Krypton (Low)", "Gemini 5 Krypton (High)"})
    )
    monkeypatch.setattr(agy, "_MODEL_ALIASES", agy._agy_aliases())
    assert agy.resolve_agy_model("krypton") == "Gemini 5 Krypton (High)"
    # medium asks for Medium, then High: the family has no Medium
    assert agy.resolve_agy_model("krypton", effort="medium") == "Gemini 5 Krypton (High)"
    assert agy.resolve_agy_model("krypton-low") == "Gemini 5 Krypton (Low)"
    # a tier the family does not have is no suffix of it
    assert agy.resolve_agy_model("krypton-medium") == "krypton-medium"
    assert agy.resolve_agy_model("Gemini 5 Krypton (Low)", effort="high", reapply_effort=True) == (
        "Gemini 5 Krypton (High)"
    )


@pytest.mark.parametrize(
    "data,reader,message",
    [
        ({"aliases": {"x": "Gemini 9 Foo (High)"}}, "_agy_aliases", "not a display name"),
        (
            {"aliases": {"argon": "Gemini 4 Argon (High)", "ARGON ": "Gemini Neon (High)"}},
            "_agy_aliases",
            "stands for both",
        ),
        ({"families": {"Gemini 9 Foo": []}}, "_agy_families", "at least one tier"),
        (
            {"renamed_families": {"Gemini 4 Neon": "Gemini 9 Foo"}},
            "_renamed_families",
            "not a family",
        ),
        (
            {"renamed_families": {"Gemini Carbon": "Gemini Neon"}},
            "_renamed_families",
            "still listed",
        ),
    ],
)
def test_models_yaml_entries_that_name_nothing_are_refused(monkeypatch, data, reader, message):
    import lionhub.providers.google._agy_models as agy
    from lionhub.providers._model_data import ModelDataError, ProviderModels

    monkeypatch.setattr(agy, "_AGY_DATA", ProviderModels(data, "models.yaml.gemini_code"))
    with pytest.raises(ModelDataError, match=message):
        getattr(agy, reader)()


def test_an_effort_is_not_folded_into_an_unlisted_name(caplog):
    with caplog.at_level(logging.WARNING, logger="antigravity-cli"):
        assert resolve_agy_model("gemini-5-foo", effort="high") == "gemini-5-foo"
    assert "is not listed in models.yaml" in caplog.text


def test_an_unlisted_name_without_an_effort_logs_nothing(caplog):
    with caplog.at_level(logging.WARNING, logger="antigravity-cli"):
        assert resolve_agy_model("gemini-5-foo") == "gemini-5-foo"
    assert caplog.text == ""
