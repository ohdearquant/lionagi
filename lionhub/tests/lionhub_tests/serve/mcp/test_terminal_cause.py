# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The typed cause of a terminal exception, from the CLI process to the job record.

The loss being closed: a failed job record said a run failed and nothing about
why, so every caller re-derived the reason from console prose. These arms hold
the two ends of that channel to the same schema, and hold the failure paths to
fail-closed — a run whose cause cannot be read must still get its record.
"""

from __future__ import annotations

import json

import pytest

from lionagi._errors import HookRefusedError, RequireHooksRefusedError
from lionagi._provider_errors import (
    ProviderAdapterError,
    ProviderAuthError,
    ProviderEmptyTurnError,
    ProviderError,
    ProviderQuotaError,
)
from lionhub.serve.mcp import _notify_hook, _terminal_cause, config, jobs
from lionhub.serve.mcp._terminal_cause import (
    DETAIL_CHARS,
    STATUS_SOURCES,
    UNKNOWN_CAUSE,
    allowed_cause_classes,
    provider_status,
    read_terminal_cause,
    write_terminal_cause,
)


@pytest.fixture
def cause_file(monkeypatch, tmp_path):
    """A configured cause path, as a spawned run would see it."""
    path = tmp_path / "terminal_cause.json"
    monkeypatch.setenv(config.CAUSE_FILE_ENV_VAR, str(path))
    return path


class TestTheClosedSetIsDerivedFromTheHierarchy:
    def test_it_holds_the_provider_errors_and_nothing_wider(self):
        """A hand-maintained list would drift from the classes it names; this
        asserts both directions, since a set that admitted everything would
        satisfy a membership check on its own."""
        allowed = allowed_cause_classes()
        assert "ProviderQuotaError" in allowed
        assert "ProviderError" in allowed
        assert UNKNOWN_CAUSE in allowed
        assert "RuntimeError" not in allowed
        assert "Exception" not in allowed

    def test_a_subclass_defined_later_is_admissible_without_a_second_edit(self):
        class ProviderInventedForThisTest(ProviderError):
            retryable = True

        assert "ProviderInventedForThisTest" in allowed_cause_classes()


class TestWhatTheWriterRecords:
    def test_a_provider_error_round_trips_with_its_retry_hint(self, cause_file):
        write_terminal_cause(ProviderQuotaError("out of quota"))
        assert read_terminal_cause(cause_file) == {
            "class": "ProviderQuotaError",
            "retryable": True,
            "status_source": "absent",
        }

    def test_a_non_retryable_provider_error_says_so(self, cause_file):
        write_terminal_cause(ProviderAuthError("bad key"))
        assert read_terminal_cause(cause_file) == {
            "class": "ProviderAuthError",
            "retryable": False,
            "status_source": "absent",
        }

    def test_a_provider_error_inside_the_stream_wrapper_is_recorded_as_itself(self, cause_file):
        """iModel re-raises a stream failure as a ValueError caused by the provider's
        error; the record names the provider's class, as the run row's reason does."""
        try:
            try:
                raise ProviderQuotaError("out of quota")
            except ProviderQuotaError as inner:
                raise ValueError(f"Failed to stream API call: {inner}") from inner
        except ValueError as wrapped:
            write_terminal_cause(wrapped)
        assert read_terminal_cause(cause_file)["class"] == "ProviderQuotaError"

    def test_a_plain_exception_is_recorded_as_looked_at_and_not_a_provider_error(self, cause_file):
        """`unknown` and absent are different answers: this one says the cause
        was read and was not one of ours, which tells a caller to stop looking
        for a provider reason rather than to go and look."""
        write_terminal_cause(RuntimeError("something else entirely"))
        assert read_terminal_cause(cause_file) == {
            "class": UNKNOWN_CAUSE,
            "retryable": False,
            "status_source": "absent",
        }

    def test_the_retry_hint_comes_from_the_class_not_from_the_instance(self, cause_file):
        """`retryable` is a class-level classification. An instance attribute of
        the same name belongs to some other subsystem's runtime state, and
        letting it through would make the stored hint mean two things."""
        exc = ProviderQuotaError("out of quota")
        exc.retryable = False  # shadows the ClassVar on this instance only
        write_terminal_cause(exc)
        assert read_terminal_cause(cause_file)["retryable"] is True

    def test_the_exceptions_message_reaches_no_part_of_the_file(self, cause_file):
        """The message is deliberately not carried, and a provider quoting a
        credential back is exactly why. Asserted over the raw bytes, not the
        parsed fields, so a message smuggled into a key or an unread field
        still fails this."""
        secret = "sk-ant-notarealkey-000111222333"
        write_terminal_cause(ProviderAuthError(f"401 from provider using {secret}"))
        raw = cause_file.read_text()
        assert secret not in raw
        assert "401" not in raw
        assert "provider using" not in raw


class TestTheWriterNeverRaisesIntoTheTerminalPath:
    """It is called while a run's real failure is propagating. Anything it
    raised would replace that failure with this one."""

    def test_no_configured_cause_file_is_a_silent_no_op(self, monkeypatch):
        monkeypatch.delenv(config.CAUSE_FILE_ENV_VAR, raising=False)
        write_terminal_cause(ProviderQuotaError("out of quota"))  # must not raise

    def test_an_unwritable_target_is_a_silent_no_op(self, monkeypatch, tmp_path):
        monkeypatch.setenv(
            config.CAUSE_FILE_ENV_VAR, str(tmp_path / "no" / "such" / "dir" / "c.json")
        )
        write_terminal_cause(ProviderQuotaError("out of quota"))  # must not raise


class TestTheReaderFailsClosed:
    def test_an_absent_file_reads_as_nothing_rather_than_as_a_cause(self, tmp_path):
        assert read_terminal_cause(tmp_path / "never-written.json") is None

    def test_no_configured_path_reads_as_nothing(self):
        assert read_terminal_cause(None) is None

    def test_malformed_json_reads_as_nothing_rather_than_raising(self, tmp_path):
        p = tmp_path / "c.json"
        p.write_text("{not json at all")
        assert read_terminal_cause(p) is None

    def test_a_json_document_that_is_not_an_object_reads_as_nothing(self, tmp_path):
        p = tmp_path / "c.json"
        p.write_text('["ProviderQuotaError"]')
        assert read_terminal_cause(p) is None

    def test_an_oversized_file_is_refused_rather_than_parsed(self, tmp_path):
        """Something other than this writer produced it, so parsing it would be
        answering about a different file."""
        p = tmp_path / "c.json"
        pad = "x" * (_terminal_cause._MAX_CAUSE_BYTES + 1)
        p.write_text(json.dumps({"class": "ProviderQuotaError", "pad": pad}))
        assert read_terminal_cause(p) is None

    def test_a_class_name_outside_the_set_is_pinned_never_stored_verbatim(self, tmp_path):
        """The writer runs in another process at another version, so an
        unrecognised value is what this should expect rather than treat as
        impossible. Pinned at the boundary that stores it."""
        p = tmp_path / "c.json"
        p.write_text(json.dumps({"class": "rm -rf /; DROP TABLE runs", "retryable": True}))
        assert read_terminal_cause(p) == {
            "class": UNKNOWN_CAUSE,
            "retryable": True,
            "status_source": "unreadable",
        }

    def test_a_non_boolean_retry_hint_becomes_false_rather_than_truthy(self, tmp_path):
        p = tmp_path / "c.json"
        p.write_text(json.dumps({"class": "ProviderQuotaError", "retryable": "yes"}))
        assert read_terminal_cause(p) == {
            "class": "ProviderQuotaError",
            "retryable": False,
            "status_source": "unreadable",
        }


def _job(monkeypatch, tmp_path) -> str:
    """A recorded job with a real directory, as submit() would have left it."""
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.delenv("LIONAGI_MCP_NOTIFY_COMMAND", raising=False)
    monkeypatch.delenv("LIONAGI_MCP_NOTIFY_SENDER", raising=False)
    monkeypatch.delenv("LIONAGI_MCP_NOTIFY_TARGET", raising=False)
    rid = jobs.new_run_id()
    config.job_dir(rid).mkdir(parents=True)
    jobs._write_job(
        {
            "run_id": rid,
            "pid": 1,
            "kind": "agent",
            "label": "t",
            "cwd": None,
            "status": "running",
            "log": None,
        }
    )
    return rid


class TestTheHookLiftsItIntoTheRecord:
    def test_a_failed_run_with_a_cause_gets_it_on_the_record(self, monkeypatch, tmp_path):
        rid = _job(monkeypatch, tmp_path)
        jobs.failure_cause_path(rid).write_text(
            json.dumps(
                {"class": "ProviderQuotaError", "retryable": True, "status_source": "absent"}
            )
        )

        assert _notify_hook.main(["--run-id", rid, "--status", "failed"]) == 0

        record = jobs._read_job(rid)
        assert record["status"] == "failed"
        assert record["failure_cause"] == {
            "class": "ProviderQuotaError",
            "retryable": True,
            "status_source": "absent",
        }

    def test_a_run_with_no_cause_file_still_gets_its_record(self, monkeypatch, tmp_path):
        """The whole point of fail-closed here: the cause is an addition to the
        record, never a precondition for having one."""
        rid = _job(monkeypatch, tmp_path)
        assert not jobs.failure_cause_path(rid).exists()

        assert _notify_hook.main(["--run-id", rid, "--status", "failed"]) == 0

        record = jobs._read_job(rid)
        assert record["status"] == "failed"
        assert record["finished_at"] is not None
        # Absent, not a placeholder: nobody reported a cause, which a caller
        # must be able to tell from a cause that was read and was `unknown`.
        assert "failure_cause" not in record

    def test_a_corrupt_cause_file_costs_the_run_neither_its_record_nor_the_hooks_exit(
        self, monkeypatch, tmp_path
    ):
        rid = _job(monkeypatch, tmp_path)
        jobs.failure_cause_path(rid).write_text("\x00\x00 not json \xff")

        assert _notify_hook.main(["--run-id", rid, "--status", "failed"]) == 0

        record = jobs._read_job(rid)
        assert record["status"] == "failed"
        assert "failure_cause" not in record

    def test_the_path_resolves_through_the_same_function_the_spawn_used(
        self, monkeypatch, tmp_path
    ):
        """Writer and reader agreeing by construction rather than by two paths
        that match today."""
        rid = _job(monkeypatch, tmp_path)
        assert jobs.failure_cause_path(rid) == config.job_dir(rid) / config.CAUSE_FILENAME

    def test_an_unknown_run_has_no_cause_path_rather_than_an_invented_one(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
        assert jobs.failure_cause_path("no-such-run") is None


class TestAnEmptyTurnCarriesItsText:
    """The one class whose text is kept. An empty turn has no provider message:
    its text is the library's own sentence and the end of the CLI's stderr, with
    credentials already removed, and that stderr is the only evidence of why the
    turn was empty.
    """

    TEXT = (
        "The CLI ended the turn without assistant text, a tool call or an error "
        "(empty_turn). Its stderr ended with: a hook refused the prompt"
    )

    def test_the_text_round_trips_as_detail(self, cause_file):
        write_terminal_cause(ProviderEmptyTurnError(self.TEXT))
        assert read_terminal_cause(cause_file) == {
            "class": "ProviderEmptyTurnError",
            "retryable": False,
            "status_source": "absent",
            "detail": self.TEXT,
        }

    def test_the_detail_is_bounded_by_the_writer(self, cause_file):
        write_terminal_cause(ProviderEmptyTurnError("y" * (DETAIL_CHARS * 2)))
        assert read_terminal_cause(cause_file)["detail"] == "y" * DETAIL_CHARS

    def test_a_detail_on_any_other_class_is_dropped_on_read(self, tmp_path):
        """The writer runs in another process at another version; the reader
        keeps text only for the class whose text it means to carry."""
        p = tmp_path / "c.json"
        p.write_text(
            json.dumps(
                {
                    "class": "ProviderAuthError",
                    "retryable": False,
                    "status_source": "absent",
                    "detail": "401 using sk-notarealkey-000111222333",
                }
            )
        )
        assert "detail" not in read_terminal_cause(p)

    @pytest.mark.parametrize("detail", ["z" * (DETAIL_CHARS + 1), "", 42, ["a"]])
    def test_a_detail_the_writer_could_not_have_written_is_dropped(self, tmp_path, detail):
        p = tmp_path / "c.json"
        p.write_text(
            json.dumps(
                {
                    "class": "ProviderEmptyTurnError",
                    "retryable": False,
                    "status_source": "absent",
                    "detail": detail,
                }
            )
        )
        cause = read_terminal_cause(p)
        assert cause["class"] == "ProviderEmptyTurnError"
        assert "detail" not in cause

    def test_the_hook_puts_it_on_the_record_as_reason_detail(self, monkeypatch, tmp_path):
        rid = _job(monkeypatch, tmp_path)
        jobs.failure_cause_path(rid).write_text(
            json.dumps(
                {
                    "class": "ProviderEmptyTurnError",
                    "retryable": False,
                    "status_source": "absent",
                    "detail": self.TEXT,
                }
            )
        )

        assert _notify_hook.main(["--run-id", rid, "--status", "failed"]) == 0

        record = jobs._read_job(rid)
        assert record["failure_cause"]["detail"] == self.TEXT
        assert record["reason_detail"] == self.TEXT

    def test_a_reason_detail_the_record_already_holds_is_kept(self, monkeypatch, tmp_path):
        rid = _job(monkeypatch, tmp_path)
        job = jobs._read_job(rid)
        job["reason_detail"] = "set before the cause was read"
        jobs._write_job(job)
        jobs.failure_cause_path(rid).write_text(
            json.dumps(
                {
                    "class": "ProviderEmptyTurnError",
                    "retryable": False,
                    "status_source": "absent",
                    "detail": self.TEXT,
                }
            )
        )

        assert _notify_hook.main(["--run-id", rid, "--status", "failed"]) == 0

        assert jobs._read_job(rid)["reason_detail"] == "set before the cause was read"


class TestARequireHooksRefusalCarriesItsText:
    """A require_hooks refusal ends a run before any provider child starts. Its text is
    lionagi's own sentence naming the hooks that would not run, so the job record and the
    notice carry it as the reason the run ended.
    """

    TEXT = (
        "agent profile 'guarded' sets require_hooks, and its leg runs on the API model "
        "provider 'openai', which applies no lionagi hooks to a leg spawned from the command "
        "line, so these would not run: hooks_external in ~/.lionagi/settings.yaml. Remove "
        "require_hooks or the hooks."
    )

    def test_the_text_round_trips_as_detail(self, cause_file):
        write_terminal_cause(RequireHooksRefusedError(self.TEXT))
        assert read_terminal_cause(cause_file) == {
            "class": "RequireHooksRefusedError",
            "retryable": False,
            "status_source": "absent",
            "detail": self.TEXT,
        }

    def test_a_plain_configuration_error_keeps_no_text(self, cause_file):
        """Only the refusal's own class is recorded with its text; its parent is not."""
        from lionagi._errors import ConfigurationError

        write_terminal_cause(ConfigurationError(self.TEXT))
        assert read_terminal_cause(cause_file) == {
            "class": UNKNOWN_CAUSE,
            "retryable": False,
            "status_source": "absent",
        }

    def test_the_record_status_and_notice_carry_it(self, monkeypatch, tmp_path):
        rid = _job(monkeypatch, tmp_path)
        monkeypatch.setenv(config.CAUSE_FILE_ENV_VAR, str(jobs.failure_cause_path(rid)))
        write_terminal_cause(RequireHooksRefusedError(self.TEXT))
        seen: list[dict] = []

        def deliver(run_id, job, status, **kw):
            seen.append(kw)
            return {"attempted": True, "ok": True, "exit_code": 0, "error": None, "command": "n"}

        monkeypatch.setattr(_notify_hook, "deliver_terminal_notice", deliver)

        assert _notify_hook.main(["--run-id", rid, "--status", "failed"]) == 0

        state = jobs.status(rid)
        assert state["status"] == "failed"
        assert state["reason_detail"] == self.TEXT
        assert jobs._read_job(rid)["failure_cause"]["class"] == "RequireHooksRefusedError"
        assert [kw["reason_detail"] for kw in seen] == [self.TEXT]


class TestAHookRefusalIsItsOwnOutcome:
    """A prompt a hook refused ends the run with its own reason code, and the job record,
    its status and the notice carry the refusal's sentence as the reason detail.
    """

    REFUSAL = HookRefusedError(
        "UserPromptSubmit", "hygiene", "refused the prompt", "no keys in prompts"
    )
    TEXT = "UserPromptSubmit hook 'hygiene' refused the prompt: no keys in prompts"

    def test_the_text_round_trips_as_detail(self, cause_file):
        write_terminal_cause(self.REFUSAL)
        assert read_terminal_cause(cause_file) == {
            "class": "HookRefusedError",
            "retryable": False,
            "status_source": "absent",
            "detail": self.TEXT,
        }

    def test_a_plain_permission_error_keeps_no_text(self, cause_file):
        write_terminal_cause(PermissionError("raw hook output"))
        assert read_terminal_cause(cause_file) == {
            "class": UNKNOWN_CAUSE,
            "retryable": False,
            "status_source": "absent",
        }

    def test_the_record_status_and_notice_carry_the_code_and_the_text(self, monkeypatch, tmp_path):
        rid = _job(monkeypatch, tmp_path)
        monkeypatch.setenv(config.CAUSE_FILE_ENV_VAR, str(jobs.failure_cause_path(rid)))
        monkeypatch.setenv(
            "LIONAGI_NOTIFY_PAYLOAD", json.dumps({"reason_code": "run.failed.hook_refused"})
        )
        write_terminal_cause(self.REFUSAL)
        seen: list[dict] = []

        def deliver(run_id, job, status, **kw):
            seen.append(kw)
            return {"attempted": True, "ok": True, "exit_code": 0, "error": None, "command": "n"}

        monkeypatch.setattr(_notify_hook, "deliver_terminal_notice", deliver)

        assert _notify_hook.main(["--run-id", rid, "--status", "failed"]) == 0

        state = jobs.status(rid)
        assert state["status"] == "failed"
        assert state["reason_detail"] == self.TEXT
        assert jobs._read_job(rid)["reason_code"] == "run.failed.hook_refused"
        assert [(kw["reason_code"], kw["reason_detail"]) for kw in seen] == [
            ("run.failed.hook_refused", self.TEXT)
        ]


class TestTheProviderStatusDiscriminator:
    """Two failures arrive as the same class with the same message prefix and
    mean opposite things. Only a status code separates them, so these arms are
    built from the two real messages that motivated the field.
    """

    # Both observed on one adapter, in one hour, in one directory. Identical up
    # to the colon; the whole difference is whether a status code appears.
    A_SERVICE_THAT_ANSWERED = (
        "agy returned status=ERROR: Eligibility check failed: "
        "UNAVAILABLE (code 503): The service is currently unavailable."
    )
    A_LOOKUP_THAT_NEVER_RESOLVED = (
        "agy returned status=ERROR: Eligibility check failed: "
        'Post "https://example.invalid/v1internal:loadCodeAssist": '
        "dial tcp: lookup example.invalid: no such host"
    )

    def test_a_received_status_is_reported_with_its_code(self):
        assert provider_status(ProviderAdapterError(self.A_SERVICE_THAT_ANSWERED)) == (
            "received",
            503,
        )

    def test_no_round_trip_reports_absent_and_carries_no_number(self):
        source, code = provider_status(ProviderAdapterError(self.A_LOOKUP_THAT_NEVER_RESOLVED))
        assert source == "absent"
        assert code is None

    def test_the_two_are_told_apart_despite_one_class_and_one_prefix(self):
        """The point of the field. Asserting each arm alone would still pass if
        both returned the same answer, which is the state that made the raw
        message look necessary."""
        answered = provider_status(ProviderAdapterError(self.A_SERVICE_THAT_ANSWERED))
        never = provider_status(ProviderAdapterError(self.A_LOOKUP_THAT_NEVER_RESOLVED))
        assert answered != never
        assert type(ProviderAdapterError(self.A_SERVICE_THAT_ANSWERED)) is type(
            ProviderAdapterError(self.A_LOOKUP_THAT_NEVER_RESOLVED)
        )

    def test_an_exception_that_cannot_be_read_is_not_reported_as_statusless(self):
        class Unreadable(Exception):
            def __str__(self) -> str:
                raise ValueError("this exception's message cannot be rendered")

        assert provider_status(Unreadable()) == ("unreadable", None)


class TestTheRecordNeverCarriesTheMessage:
    """The credential argument that justifies storing a code instead of the
    message has to be enforced by the code. A reader of the commit message is
    not a control.
    """

    def test_no_fragment_of_the_message_reaches_the_file(self, tmp_path, monkeypatch):
        secret = "sk-liveTOKEN9f3a2b7c1d"
        exc = ProviderAdapterError(
            f"agy returned status=ERROR: UNAVAILABLE (code 503): rejected key {secret} at host vault.internal"
        )
        target = tmp_path / "cause.json"
        monkeypatch.setenv(config.CAUSE_FILE_ENV_VAR, str(target))
        write_terminal_cause(exc)

        raw = target.read_text()
        assert secret not in raw
        # Every whitespace-separated run in the message long enough to be a
        # value rather than a connective: none of them may appear.
        for token in {t for t in str(exc).replace(":", " ").split() if len(t) > 5}:
            assert token not in raw, f"the message fragment {token!r} reached the record"

    def test_only_a_closed_set_of_strings_is_ever_stored(self, tmp_path, monkeypatch):
        """Substring checks catch what a test author thought to look for. This
        asserts the shape instead: every string in the record comes from a set
        this module owns, so an added field carrying provider prose fails here
        without anyone having predicted its wording.
        """
        exc = ProviderAdapterError(
            "agy returned status=ERROR: UNAVAILABLE (code 503): db://user:hunter2@internal-host/prod"
        )
        target = tmp_path / "cause.json"
        monkeypatch.setenv(config.CAUSE_FILE_ENV_VAR, str(target))
        write_terminal_cause(exc)

        stored = json.loads(target.read_text())
        allowed = allowed_cause_classes() | STATUS_SOURCES
        for key, value in stored.items():
            if isinstance(value, str):
                assert value in allowed, f"{key} carries free text: {value!r}"
            else:
                assert isinstance(value, (bool, int)), (
                    f"{key} is neither a known string nor a number"
                )

    def test_the_status_code_does_survive(self, tmp_path, monkeypatch):
        """The companion arm. Storing nothing at all would satisfy every
        assertion above, so the field has to be shown present and correct."""
        exc = ProviderAdapterError("agy returned status=ERROR: UNAVAILABLE (code 503): unavailable")
        target = tmp_path / "cause.json"
        monkeypatch.setenv(config.CAUSE_FILE_ENV_VAR, str(target))
        write_terminal_cause(exc)

        stored = json.loads(target.read_text())
        assert stored["status_source"] == "received"
        assert stored["provider_status"] == 503


class TestAbsentStatusIsItsOwnState:
    def test_absent_never_becomes_a_number(self, tmp_path, monkeypatch):
        exc = ProviderAdapterError("agy returned status=ERROR: dial tcp: no such host")
        target = tmp_path / "cause.json"
        monkeypatch.setenv(config.CAUSE_FILE_ENV_VAR, str(target))
        write_terminal_cause(exc)

        stored = json.loads(target.read_text())
        assert stored["status_source"] == "absent"
        assert "provider_status" not in stored, (
            "a missing status must be missing, not zero and not null-shaped"
        )

    def test_a_reader_cannot_turn_a_bool_into_status_one(self, tmp_path):
        """isinstance(True, int) is True in Python, so a `true` in this field
        would otherwise read back as status 1 — a valid-looking code invented
        from a value that is not one."""
        target = tmp_path / "cause.json"
        target.write_text(
            json.dumps(
                {
                    "class": "ProviderAdapterError",
                    "retryable": False,
                    "status_source": "received",
                    "provider_status": True,
                }
            )
        )
        cause = read_terminal_cause(target)
        assert "provider_status" not in cause
        assert cause["status_source"] == "unreadable"

    def test_a_status_source_this_reader_does_not_know_is_unreadable_not_absent(self, tmp_path):
        target = tmp_path / "cause.json"
        target.write_text(
            json.dumps(
                {"class": "ProviderAdapterError", "retryable": False, "status_source": "invented"}
            )
        )
        assert read_terminal_cause(target)["status_source"] == "unreadable"


class TestARecordFromABeforeTheFieldExisted:
    def test_a_cause_written_without_a_status_source_reads_as_unreadable(self, tmp_path):
        """The writer runs in another process at another version, so a file
        predating this field is a real shape to expect. It reads as unreadable
        rather than absent, because a writer that never looked and a writer that
        looked and found none are different facts, and only the second is a
        measurement a caller may act on.
        """
        p = tmp_path / "c.json"
        p.write_text(json.dumps({"class": "ProviderQuotaError", "retryable": True}))
        cause = read_terminal_cause(p)
        assert cause["status_source"] == "unreadable"
        assert "provider_status" not in cause
        # The fields that did exist still survive: a new field must not cost a
        # caller the ones it already had.
        assert cause["class"] == "ProviderQuotaError"
        assert cause["retryable"] is True
