# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"Run teardown reason classification."

from __future__ import annotations

import pytest

from lionhub.state.reasons import VALID_REASON_CODES, RunReasons


class TestTeardownReasonResolution:
    """Smoke tests for the cli/agent.py _resolve_run_reason() helper.

    The full CLI path is tested in lionhub/tests/lionhub_tests/serve/cli/test_agent_*; here we only
    verify the mapping each terminal status produces is in the namespace.
    """

    def test_each_terminal_status_maps_to_a_valid_reason_code(self):
        from lionhub.orchestration.runs import resolve_run_reason as _resolve_run_reason

        cases = [
            ("completed", None),
            ("failed", RuntimeError("boom")),
            ("failed", None),  # bare failed with no exception
            ("timed_out", None),
            ("aborted", None),
            ("cancelled", None),
        ]
        for status, exc in cases:
            code, summary, evidence = _resolve_run_reason(
                status=status,
                exception=exc,
            )
            assert code in VALID_REASON_CODES, (
                f"({status}, {type(exc).__name__ if exc else 'None'}) -> "
                f"{code!r} not in VALID_REASON_CODES"
            )
            assert isinstance(summary, str) and summary, "summary must be non-empty"

    def test_failed_with_exception_embeds_class_name(self):
        from lionhub.orchestration.runs import resolve_run_reason as _resolve_run_reason

        _, summary, _ = _resolve_run_reason(
            status="failed",
            exception=ValueError("bad input"),
        )
        assert "ValueError" in summary
        assert "bad input" in summary

    def test_non_provider_exception_stays_generic_failed_exception(self):
        """A plain RuntimeError (not a classified ProviderError) must keep the
        generic bucket — only provider-classified failures get the retryable
        split below."""
        from lionhub.orchestration.runs import resolve_run_reason as _resolve_run_reason

        code, _, _ = _resolve_run_reason(status="failed", exception=RuntimeError("boom"))
        assert code == RunReasons.FAILED_EXCEPTION

    @pytest.mark.parametrize(
        "cls_name,message,expected",
        [
            ("ProviderQuotaError", "usage limit reached", "retryable"),
            ("ProviderCapacityError", "model is at capacity", "retryable"),
            ("ProviderStreamDisconnectError", "stream disconnected before completion", "retryable"),
            ("ProviderAdapterError", "agy returned status=ERROR", "retryable"),
            ("ProviderAuthError", "not logged in", "auth"),
            ("ProviderContextError", "context window exceeded", "nonretryable"),
            ("ProviderUnsupportedModelError", "model is not supported", "nonretryable"),
            ("ProviderSafetyError", "flagged for cybersecurity risk", "nonretryable"),
            # The unclassified base class defaults to non-retryable.
            ("ProviderError", "something unrecognized went wrong", "nonretryable"),
        ],
    )
    def test_classified_provider_error_maps_to_retryable_reason_code(
        self, cls_name, message, expected
    ):
        """A terminal ProviderError subclass must carry a reason code that
        distinguishes retryable from non-retryable — the rank-2 reliability
        cohort's classification requirement (ADR-0057 vocabulary)."""
        import lionagi._provider_errors as provider_errors
        from lionhub.orchestration.runs import resolve_run_reason as _resolve_run_reason

        error_cls = getattr(provider_errors, cls_name)
        code, summary, _ = _resolve_run_reason(status="failed", exception=error_cls(message))

        assert code == f"run.failed.provider_{expected}"
        assert code in VALID_REASON_CODES
        assert cls_name in summary

    def test_a_provider_error_wrapped_by_the_model_stream_keeps_its_reason(self):
        """iModel re-raises every stream failure as a ValueError; the provider's typed error
        rides as its cause and decides the reason."""
        from lionagi._provider_errors import ProviderQuotaError
        from lionhub.orchestration.runs import resolve_run_reason as _resolve_run_reason

        try:
            try:
                raise ProviderQuotaError("Claude Code said: You've hit your session limit")
            except ProviderQuotaError as quota:
                raise ValueError(f"Failed to stream API call: {quota}") from quota
        except ValueError as wrapped:
            code, summary, _ = _resolve_run_reason(status="failed", exception=wrapped)

        assert code == RunReasons.FAILED_PROVIDER_RETRYABLE
        assert summary == "ProviderQuotaError: Claude Code said: You've hit your session limit"

        plain = ValueError("Failed to stream API call: boom")
        plain.__cause__ = RuntimeError("boom")
        assert (
            _resolve_run_reason(status="failed", exception=plain)[0] == RunReasons.FAILED_EXCEPTION
        )

    def test_a_hook_refusal_has_its_own_reason_and_only_its_own_sentence(self):
        """A prompt a hook refused ends the run as run.failed.hook_refused. The summary is
        the refusal's sentence, never the output that rides as its cause."""
        from lionagi._errors import HookRefusedError
        from lionhub.orchestration.runs import resolve_run_reason as _resolve_run_reason

        try:
            try:
                raise HookRefusedError(
                    "UserPromptSubmit", "hygiene", "refused the prompt", "no keys in prompts"
                ) from RuntimeError("raw hook output")
            except HookRefusedError as refusal:
                raise ValueError("turn failed") from refusal
        except ValueError as wrapped:
            code, summary, _ = _resolve_run_reason(status="failed", exception=wrapped)

        assert code == RunReasons.FAILED_HOOK_REFUSED == "run.failed.hook_refused"
        assert code in VALID_REASON_CODES
        assert summary == "UserPromptSubmit hook 'hygiene' refused the prompt: no keys in prompts"

        plain = PermissionError("a guard said no")
        assert (
            _resolve_run_reason(status="failed", exception=plain)[0] == RunReasons.FAILED_EXCEPTION
        )


@pytest.mark.parametrize(
    ("message", "error_name", "code", "delay"),
    [
        (
            'invalid model selection (--model "Example"): model Example is not recognized as a known model',
            "ProviderInvalidModelError",
            "run.failed.provider_invalid_model",
            None,
        ),
        (
            "Individual quota reached. Please upgrade your subscription. Resets in 97h24m28s.",
            "ProviderQuotaExhaustedError",
            "run.failed.provider_quota_exhausted",
            350668,
        ),
        (
            "Individual quota reached. Resets in 2m.",
            "ProviderQuotaExhaustedError",
            "run.failed.provider_quota_exhausted",
            120,
        ),
        (
            "Individual quota reached. Resets in 1hXYZ.",
            "ProviderQuotaExhaustedError",
            "run.failed.provider_quota_exhausted",
            None,
        ),
        (
            "authentication failed or timed out",
            "ProviderAuthError",
            "run.failed.provider_auth",
            None,
        ),
    ],
)
def test_agy_terminal_error_carries_the_run_reason_and_reset(
    message, error_name, code, delay, tmp_path, monkeypatch
):
    from lionagi._provider_errors import classify_provider_error
    from lionhub.orchestration.runs import resolve_run_reason
    from lionhub.serve.mcp import config
    from lionhub.serve.mcp._terminal_cause import read_terminal_cause, write_terminal_cause

    cause = classify_provider_error(f"agy returned status=ERROR: {message}", status="ERROR")
    assert type(cause).__name__ == error_name
    assert cause.retryable is False
    assert getattr(cause, "retry_after_seconds", None) == delay
    wrapped = ValueError("stream closed")
    wrapped.__cause__ = cause
    assert resolve_run_reason(status="failed", exception=wrapped)[0] == code
    path = tmp_path / "cause.json"
    monkeypatch.setenv(config.CAUSE_FILE_ENV_VAR, str(path))
    write_terminal_cause(wrapped)
    recorded = read_terminal_cause(path)
    assert recorded["class"] == error_name
    assert recorded["retryable"] is False
    assert recorded.get("retry_after_seconds") == delay


@pytest.mark.parametrize("status", [None, 429])
@pytest.mark.parametrize(
    "message",
    [
        "Quota exceeded. Check your plan and billing details.",
        "You exceeded your current quota, please check your plan and billing details.",
    ],
)
def test_a_codex_spend_limit_is_quota_exhausted_not_a_generic_error(
    message, status, tmp_path, monkeypatch
):
    from lionagi._provider_errors import ProviderQuotaExhaustedError, classify_provider_error
    from lionhub.orchestration.runs import resolve_run_reason
    from lionhub.serve.mcp import config
    from lionhub.serve.mcp._terminal_cause import read_terminal_cause, write_terminal_cause

    cause = classify_provider_error(message, status=status)
    assert type(cause) is ProviderQuotaExhaustedError
    assert cause.retryable is False
    assert cause.retry_after_seconds is None
    wrapped = ValueError("stream closed")
    wrapped.__cause__ = cause
    assert resolve_run_reason(status="failed", exception=wrapped)[0] == (
        "run.failed.provider_quota_exhausted"
    )
    path = tmp_path / "cause.json"
    monkeypatch.setenv(config.CAUSE_FILE_ENV_VAR, str(path))
    write_terminal_cause(wrapped)
    recorded = read_terminal_cause(path)
    assert recorded["class"] == "ProviderQuotaExhaustedError"
    assert recorded["retryable"] is False
    assert "retry_after_seconds" not in recorded


@pytest.mark.parametrize(
    ("message", "status", "error_name", "retryable"),
    [
        # A usage limit that names its reset waits for it; a scheduler may retry then.
        (
            "You've hit your usage limit. Try again at Jul 6th, 2026 11:08 PM.",
            None,
            "ProviderQuotaError",
            True,
        ),
        # Quota wording alone, without the billing sentence, is not a spend limit.
        ("quota exceeded", None, "ProviderError", False),
        # Another explicit status keeps precedence over quoted billing text.
        ("Quota exceeded. Check your plan and billing details.", 400, "ProviderError", False),
    ],
)
def test_spend_limit_wording_is_read_only_where_it_is_the_refusal(
    message, status, error_name, retryable
):
    from lionagi._provider_errors import classify_provider_error

    cause = classify_provider_error(message, status=status)
    assert type(cause).__name__ == error_name
    assert cause.retryable is retryable
