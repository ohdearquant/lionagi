# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Additive schema definitions consumed by StateDB's runtime migrations."""

from __future__ import annotations

MIGRATION_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "sessions": [
        ("updated_at", "REAL"),
        ("cc_session_id", "TEXT"),
        # The CLI run this session belongs to; NULL on rows created before
        # this migration and on sessions that were not started by a run.
        ("run_id", "TEXT"),
        ("cli_worker_generation", "TEXT"),
        ("user_label", "TEXT"),
        ("playbook_name", "TEXT"),
        ("agent_name", "TEXT"),
        ("invocation_kind", "TEXT"),
        ("show_topic", "TEXT"),
        ("show_play_name", "TEXT"),
        ("artifacts_path", "TEXT"),
        ("source_kind", "TEXT"),
        ("status", "TEXT"),
        ("started_at", "REAL"),
        ("ended_at", "REAL"),
        # Per-row provenance for repaired/imported end times. INTEGER keeps
        # SQLite/PostgreSQL migration DDL portable (0=false, 1=true).
        ("ended_at_is_approximate", "INTEGER NOT NULL DEFAULT 0"),
        # Activity marker for staleness detection (read by ADR-0057 D6).
        ("last_message_at", "REAL"),
        # Live flow phase for the `li monitor` PHASE column.
        ("current_phase", "TEXT"),
        # Optional FK to invocations table.
        ("invocation_id", "TEXT"),
        ("engine_preset_id", "TEXT"),
        # Provenance disclosure columns.
        ("model", "TEXT"),
        ("provider", "TEXT"),
        ("effort", "TEXT"),
        ("agent_hash", "TEXT"),
        # ADR-0063: project detection for session organization.
        ("project", "TEXT"),
        ("project_source", "TEXT"),
        # ADR-0057: denormalized current status reason (hot read path).
        ("status_reason_code", "TEXT"),
        ("status_reason_summary", "TEXT"),
        ("status_evidence_refs", "JSON"),
        # ADR-0064: resolved artifact contract and teardown result.
        ("artifact_contract_json", "JSON"),
        ("artifact_verification_json", "JSON"),
        # Run usage populated at RunEnd.
        ("input_tokens", "INTEGER"),
        ("output_tokens", "INTEGER"),
        ("total_cost_usd", "REAL"),
        ("num_turns", "INTEGER"),
        ("duration_ms", "REAL"),
        # Reconciled here so the indexes below have columns to be built on;
        # a store old enough to predate them must still open.
        ("first_msg_id", "TEXT"),
        ("last_msg_id", "TEXT"),
        ("progression_id", "TEXT"),
    ],
    "branches": [
        ("system_msg_id", "TEXT"),
        # Reconciled here so the index below it has a column to be built on;
        # a store old enough to predate the column must still open.
        ("progression_id", "TEXT"),
        # Per-branch provenance.
        ("model", "TEXT"),
        ("provider", "TEXT"),
        ("agent_name", "TEXT"),
        ("status", "TEXT"),
        ("started_at", "REAL"),
        ("ended_at", "REAL"),
    ],
    "shows": [
        ("status_source", "TEXT NOT NULL DEFAULT 'unknown'"),
        # ADR-0057.
        ("status_reason_code", "TEXT"),
        ("status_reason_summary", "TEXT"),
        ("status_evidence_refs", "JSON"),
    ],
    "plays": [
        # ADR-0057.
        ("status_reason_code", "TEXT"),
        ("status_reason_summary", "TEXT"),
        ("status_evidence_refs", "JSON"),
    ],
    "invocations": [
        # ADR-0057.
        ("status_reason_code", "TEXT"),
        ("status_reason_summary", "TEXT"),
        ("status_evidence_refs", "JSON"),
    ],
    "teams": [
        # ADR-0057.
        ("status_reason_code", "TEXT"),
        ("status_reason_summary", "TEXT"),
        ("status_evidence_refs", "JSON"),
    ],
    "session_controls": [
        # When a consumer claimed the row. NULL on rows created before this
        # migration and on rows no consumer has claimed.
        ("claimed_at", "REAL"),
    ],
    "artifacts": [
        # Nullable in ALTER TABLE because expressions aren't valid
        # column defaults there; insert_artifact() always sets this.
        ("updated_at", "REAL"),
    ],
    "schedules": [
        # YAML flow spec column added by sched-yaml feature.
        ("action_flow_yaml", "TEXT"),
        # One-shot / bounded-run semantics: NULL means unlimited.
        ("max_runs", "INTEGER"),
        # Cumulative spend budget: NULL means unlimited.
        ("budget_usd", "REAL"),
        ("budget_tokens", "INTEGER"),
        # Rolling-window fire cap: {max_fires, window_sec}; NULL is unlimited.
        ("rate_limit", "JSON"),
        # Metric threshold alerts: {metric, op, value, window_minutes}
        # config blob + the cooldown timestamp of the last breach fire.
        ("threshold_config", "JSON"),
        ("last_alert_at", "REAL"),
        # Completed threshold evaluations, including healthy no-breach ticks.
        ("last_evaluated_at", "REAL"),
        # Observer self-health: last healthy (2xx/304) github_poll() read,
        # and the consecutive-401 counter (resets only on a healthy read).
        ("last_healthy_poll_at", "REAL"),
        ("poller_consecutive_401", "INTEGER NOT NULL DEFAULT 0"),
        # New accounting starts at zero; prior HTTP/dispatch history is not inferred.
        ("poller_consecutive_cap_no_dispatch", "INTEGER NOT NULL DEFAULT 0"),
        ("poller_last_capped_page_limit", "INTEGER"),
        ("poller_target_generation", "INTEGER NOT NULL DEFAULT 0"),
        # Bounded retry for a fire that refuses before dispatching: which
        # event the streak applies to, and how many times it has refused.
        ("predispatch_refusal_event", "TEXT"),
        ("predispatch_refusal_count", "INTEGER NOT NULL DEFAULT 0"),
        # ADR-0070 delta 1: persisted per-schedule execution root, captured
        # once at creation. NULL on rows created before this migration.
        ("action_cwd", "TEXT"),
        # Allow-listed executable + templated argv for the
        # 'command' action kind.
        ("action_command", "TEXT"),
        ("action_command_args", "JSON"),
        # Declarative ScheduleSet layer: versioned identity, resolved
        # snapshot + digest, and set ownership. NULL on legacy/quick-create rows.
        ("spec_version", "TEXT"),
        ("managed_by", "TEXT"),
        ("owner_key", "TEXT"),
        # The project and member name a declared row was resolved from.
        ("declared_project", "TEXT"),
        ("declared_name", "TEXT"),
        ("authored_spec", "JSON"),
        ("resolved_target", "JSON"),
        ("resolved_digest", "TEXT"),
        ("resolved_timezone", "TEXT"),
        # The zone a cron schedule was last actually resolved in, plus how
        # that zone was arrived at. NULL on rows not resolved since this
        # migration; the scheduler stamps them at startup and at each fire.
        ("effective_timezone", "TEXT"),
        ("effective_timezone_source", "TEXT"),
        # Terminal notification: filtered callback on the spawned invocation.
        ("notify_on", "JSON"),
        ("notify_command", "TEXT"),
    ],
    "schedule_runs": [
        # ADR-0057: schedule_runs originally had no updated_at.
        # update_status() writes it, so it must exist.
        ("updated_at", "REAL"),
        ("status_reason_code", "TEXT"),
        ("status_reason_summary", "TEXT"),
        ("status_evidence_refs", "JSON"),
        # ADR-0071 D2 / ADR-0071: durable queue columns.
        ("queued_at", "REAL"),
        ("leased_by", "TEXT"),
        ("lease_expires_at", "REAL"),
        ("concurrency_key", "TEXT"),
        # ADR-0071 D2: task-application provenance columns.
        ("required_capabilities", "JSON"),
        ("execution_target", "TEXT"),
        ("library_ref", "TEXT"),
        ("library_content_hash", "TEXT"),
        # ADR-0071 D4: bounds the lease-expiry recovery loop (worker.py's reaper).
        ("lease_attempts", "INTEGER NOT NULL DEFAULT 0"),
        # Delivery-contract marker: stamped once the scheduler engine
        # confirms the external process was actually launched. NULL on a
        # row whose occurrence-insert transaction committed but launch was
        # never confirmed -- see the CREATE TABLE comment in schema.sql.
        ("dispatched_at", "REAL"),
        # Nullable sidecar metadata blob for resuming a run, shaped like an
        # Element.to_dict(mode="db") payload. NULL means no resume state
        # has been captured for this run.
        ("resume_packet", "JSON"),
        # What became of a github run's result notice; NULL when none was due.
        ("notice", "JSON"),
        # Every schedule_runs table this package creates has chain_parent_id. A table
        # built another way may not, and idx_sched_runs_chain_parent below cannot be
        # created without it.
        ("chain_parent_id", "TEXT REFERENCES schedule_runs(id)"),
    ],
    # engine run persistence; created via schema.sql, these columns allow
    # ALTER TABLE on existing databases that pre-date this table
    "engine_runs": [
        ("id", "TEXT NOT NULL"),
        ("kind", "TEXT NOT NULL"),
        ("spec_json", "JSON NOT NULL"),
        ("status", "TEXT NOT NULL DEFAULT 'running'"),
        ("started_at", "REAL NOT NULL"),
        ("ended_at", "REAL"),
        ("session_id", "TEXT"),
        ("invocation_id", "TEXT"),
        ("signal_session_id", "TEXT"),
        ("parent_session_id", "TEXT"),
        ("outcome_json", "JSON"),
        ("export_dir", "TEXT"),
        ("error", "TEXT"),
    ],
    # Fencing revision added after attention_dispositions/history already
    # shipped (schema_version was never bumped for their original add, so a
    # store carrying them predates this column too). DEFAULT 1 only
    # satisfies ALTER TABLE's NOT NULL requirement -- StateDB's one-time
    # attention-dispositions backfill raises pre-existing rows to their true
    # history-derived count.
    "attention_dispositions": [
        ("revision", "INTEGER NOT NULL DEFAULT 1"),
    ],
    # Global append-order counter, added alongside attention_dispositions
    # .revision above. DEFAULT 0 is a placeholder for the ALTER TABLE NOT
    # NULL requirement only -- 0 never survives the backfill, which assigns
    # every pre-existing row a real (created_at, id)-ordered value.
    "attention_disposition_history": [
        ("sequence", "INTEGER NOT NULL DEFAULT 0"),
    ],
    # ADR-0059: durable dispatch outbox; see engine_runs above re ALTER TABLE
    "dispatch_outbox": [
        ("id", "TEXT NOT NULL"),
        ("kind", "TEXT NOT NULL"),
        ("deliver_to", "TEXT NOT NULL"),
        ("payload", "JSON NOT NULL"),
        ("dedup_key", "TEXT"),
        ("status", "TEXT NOT NULL DEFAULT 'pending'"),
        ("attempt", "INTEGER NOT NULL DEFAULT 0"),
        ("max_attempts", "INTEGER NOT NULL DEFAULT 8"),
        ("next_attempt_at", "REAL NOT NULL"),
        ("ack_required", "INTEGER NOT NULL DEFAULT 0"),
        ("ack_token", "TEXT"),
        ("session_id", "TEXT"),
        ("schedule_run_id", "TEXT"),
        ("last_error", "TEXT"),
        ("created_at", "REAL NOT NULL"),
        ("expires_at", "REAL"),
        ("updated_at", "REAL"),
    ],
    # Who granted or denied an approval, recorded on the approval and on its granted or
    # denied evidence row. NULL on rows written before the columns and on an unattributed
    # decision.
    "approvals": [
        ("decision_principal_id", "TEXT"),
        ("decision_epoch", "TEXT"),
        ("decision_method", "TEXT"),
        ("decision_origin", "TEXT"),
        ("decision_scope", "TEXT"),
    ],
    "approval_evidence": [
        ("decision_principal_id", "TEXT"),
        ("decision_epoch", "TEXT"),
        ("decision_method", "TEXT"),
        ("decision_origin", "TEXT"),
        ("decision_scope", "TEXT"),
    ],
    # When a result_within head was found to have its completed result, so the deadline
    # pass reads it no more. NULL on rows written before the column and on unsettled heads.
    "schedule_result_heads": [
        ("settled_at", "REAL"),
    ],
}

# metadata.create_all() skips indexes when their table already exists, so
# idempotent DDL for indexes introduced after deployment lives here instead.
# These index the child keys of messages(id) for prune's delete-scan cost,
# not for any query -- see schema.sql for the measurement.
_MESSAGE_POINTER_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_sessions_first_msg_id ON sessions(first_msg_id)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_last_msg_id ON sessions(last_msg_id)",
    "CREATE INDEX IF NOT EXISTS idx_branches_system_msg_id ON branches(system_msg_id)",
    # Same shape one level up: progressions(id) is the parent of these two.
    "CREATE INDEX IF NOT EXISTS idx_sessions_progression_id ON sessions(progression_id)",
    "CREATE INDEX IF NOT EXISTS idx_branches_progression_id ON branches(progression_id)",
)

# attention_disposition_history predates its `sequence` column on a store
# already carrying the table (see attention_disposition_history above), so
# metadata.create_all() never issues this CREATE INDEX for it either -- same
# reasoning as _MESSAGE_POINTER_INDEXES. Must run after StateDB's
# attention-dispositions backfill assigns unique sequence values, or the
# uniqueness check fails against the ALTER TABLE ... DEFAULT 0 placeholder.
_ATTENTION_HISTORY_SEQUENCE_INDEX = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_attention_disposition_history_sequence "
    "ON attention_disposition_history(sequence)",
)

_ENGINE_PRESET_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_sessions_engine_preset_recent "
    "ON sessions(engine_preset_id, created_at DESC, id DESC) WHERE engine_preset_id IS NOT NULL",
)

# Declaring an index in the table metadata only reaches databases created after
# the declaration: `metadata.create_all` skips a table that already exists, and
# skips its indexes with it. Every store that predates the declaration therefore
# keeps running the query the index exists to fix. That is what this table is
# for, and an index that lives only in the metadata is an index most installs
# will never have.
_ACTIVE_SNAPSHOT_CHILD_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_sessions_invocation_status_created "
    "ON sessions(invocation_id, status, created_at, id) WHERE invocation_id IS NOT NULL",
)

# Pruning a run clears chain_parent_id on schedule_runs and schedule_run_id on
# dispatch_outbox for every row that points at it, and pruning a session clears
# session_id on dispatch_outbox. None of those foreign-key columns had an index,
# so each of those UPDATEs had nothing to seek with; stores created before the
# declaration get the indexes from this table.
_PRUNE_REFERENCE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_sched_runs_chain_parent "
    "ON schedule_runs(chain_parent_id) WHERE chain_parent_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_dispatch_outbox_schedule_run "
    "ON dispatch_outbox(schedule_run_id) WHERE schedule_run_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_dispatch_outbox_session "
    "ON dispatch_outbox(session_id) WHERE session_id IS NOT NULL",
)

# The dispatch list's newest-first order. Stores created before the declaration get
# the index from this table, for the same reason as the indexes above.
_DISPATCH_LIST_ORDER_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_dispatch_outbox_created "
    "ON dispatch_outbox(created_at DESC, id)",
)

RECENT_VISIBLE_INDEXES = {
    direction: (
        "CREATE INDEX IF NOT EXISTS idx_sessions_recent_visible "
        f"ON sessions(updated_at {direction}) "
        "WHERE node_metadata IS NULL OR NOT json_valid(node_metadata) "
        "OR json_extract(node_metadata, '$.engine_parent_run_id') IS NULL"
    )
    for direction in ("ASC", "DESC")
}

# One Codex thread belongs to one interactive session. The statement that claims a thread
# checks that no other row holds it, which is enough where writes are serialized (SQLite); on
# PostgreSQL two claims can both pass that check before either commits, and this index refuses
# the second. A store that already holds one thread on two rows cannot build it, so StateDB
# reads CODEX_THREAD_DUPLICATES first and, while any exist, leaves the index off and logs them.
CODEX_THREAD_INDEX = "idx_interactive_sessions_codex_thread"
_CODEX_THREAD_INDEXES = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {CODEX_THREAD_INDEX} "
    "ON interactive_sessions(provider_session_id) WHERE provider = 'codex'",
)
CODEX_THREAD_DUPLICATES = (
    "SELECT id, provider_session_id FROM interactive_sessions "
    "WHERE provider = 'codex' AND provider_session_id IN ("
    "SELECT provider_session_id FROM interactive_sessions "
    "WHERE provider = 'codex' AND provider_session_id IS NOT NULL "
    "GROUP BY provider_session_id HAVING COUNT(*) > 1) "
    "ORDER BY provider_session_id, id"
)

MIGRATION_INDEXES: dict[str, tuple[str, ...]] = {
    "sqlite": (
        "CREATE INDEX IF NOT EXISTS idx_sessions_status_updated "
        "ON sessions(status, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_sessions_cc_session "
        "ON sessions(cc_session_id) WHERE cc_session_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_schedules_owner_key "
        "ON schedules(owner_key) WHERE owner_key IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_sessions_run_id "
        "ON sessions(run_id) WHERE run_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_cli_worker_spawns_session "
        "ON cli_worker_spawns(session_id, confirmed_empty_at, generation_id)",
        "CREATE INDEX IF NOT EXISTS idx_sessions_terminal_missing_end ON sessions(id) "
        "WHERE ended_at IS NULL AND status IN "
        "('completed','completed_empty','failed','timed_out','aborted','cancelled')",
        *_MESSAGE_POINTER_INDEXES,
        "CREATE INDEX IF NOT EXISTS idx_branches_session_created "
        "ON branches(session_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_engine_runs_started_id "
        "ON engine_runs(started_at DESC, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_engine_runs_invocation "
        "ON engine_runs(invocation_id) WHERE invocation_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_engine_runs_signal_session "
        "ON engine_runs(signal_session_id) WHERE signal_session_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_engine_runs_parent_session "
        "ON engine_runs(parent_session_id) WHERE parent_session_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_invocations_reaper ON invocations(status, started_at, id)",
        *_ATTENTION_HISTORY_SEQUENCE_INDEX,
        *_ACTIVE_SNAPSHOT_CHILD_INDEX,
        *_ENGINE_PRESET_INDEX,
        "CREATE INDEX IF NOT EXISTS idx_status_transitions_unclassified "
        "ON status_transitions(id) WHERE delivery_eligible IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_status_transitions_eligible_order "
        "ON status_transitions(created_at, id) WHERE delivery_eligible IS TRUE",
        *_PRUNE_REFERENCE_INDEXES,
        *_DISPATCH_LIST_ORDER_INDEX,
        *_CODEX_THREAD_INDEXES,
    ),
    "postgresql": (
        "CREATE INDEX IF NOT EXISTS idx_sessions_status_updated "
        "ON sessions(status, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_sessions_cc_session "
        "ON sessions(cc_session_id) WHERE cc_session_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_schedules_owner_key "
        "ON schedules(owner_key) WHERE owner_key IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_sessions_run_id "
        "ON sessions(run_id) WHERE run_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_cli_worker_spawns_session "
        "ON cli_worker_spawns(session_id, confirmed_empty_at, generation_id)",
        "CREATE INDEX IF NOT EXISTS idx_sessions_terminal_missing_end ON sessions(id) "
        "WHERE ended_at IS NULL AND status IN "
        "('completed','completed_empty','failed','timed_out','aborted','cancelled')",
        *_MESSAGE_POINTER_INDEXES,
        "CREATE INDEX IF NOT EXISTS idx_branches_session_created "
        "ON branches(session_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_engine_runs_started_id "
        "ON engine_runs(started_at DESC, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_engine_runs_invocation "
        "ON engine_runs(invocation_id) WHERE invocation_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_engine_runs_signal_session "
        "ON engine_runs(signal_session_id) WHERE signal_session_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_engine_runs_parent_session "
        "ON engine_runs(parent_session_id) WHERE parent_session_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_invocations_reaper ON invocations(status, started_at, id)",
        *_ATTENTION_HISTORY_SEQUENCE_INDEX,
        *_ACTIVE_SNAPSHOT_CHILD_INDEX,
        *_ENGINE_PRESET_INDEX,
        "CREATE INDEX IF NOT EXISTS idx_status_transitions_unclassified "
        "ON status_transitions(id) WHERE delivery_eligible IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_status_transitions_eligible_order "
        "ON status_transitions(created_at, id) WHERE delivery_eligible IS TRUE",
        *_PRUNE_REFERENCE_INDEXES,
        *_DISPATCH_LIST_ORDER_INDEX,
        *_CODEX_THREAD_INDEXES,
    ),
}


def _widen_sessions_check(name: str, column: str, values: tuple[str, ...], marker: str) -> str:
    """A PostgreSQL statement that replaces a narrow CHECK on ``sessions``.

    ``metadata.create_all`` only creates missing tables, so a store that
    already had ``sessions`` keeps whatever CHECK it was created with, and a
    value added to the declared vocabulary afterwards is rejected by the
    store that has been running longest. SQLite gets this from
    ``_rebuild_legacy_sessions_table``, which returns early on every other
    dialect.

    ``marker`` is the newest value in the vocabulary: its absence from the
    live definition is what identifies a constraint that predates it, so the
    statement is a no-op once applied and does not take the table's lock on
    every open. A constraint that is absent entirely is left alone, for the
    same reason the SQLite side leaves it: a column with no CHECK already
    accepts every value.
    """
    if marker not in values:
        raise ValueError(f"{marker!r} is not in the vocabulary it marks: {values!r}")
    allowed = ", ".join(f"'{value}'" for value in values)
    # Every interpolated part is a literal written in the table below, and a
    # constraint name cannot be bound as a parameter in any case.
    return f"""
DO $$
DECLARE existing text;
BEGIN
  SELECT pg_get_constraintdef(c.oid) INTO existing
    FROM pg_constraint c
    JOIN pg_class t ON t.oid = c.conrelid
   WHERE c.conname = '{name}' AND t.relname = 'sessions';
  IF existing IS NOT NULL AND existing NOT LIKE '%{marker}%' THEN
    ALTER TABLE sessions DROP CONSTRAINT {name};
    ALTER TABLE sessions ADD CONSTRAINT {name}
      CHECK ({column} IS NULL OR {column} IN ({allowed}));
  END IF;
END $$;
"""  # noqa: S608


# Statements that reconcile an existing table's constraints with the declared
# schema. SQLite is absent on purpose: it cannot alter a CHECK in place, and
# StateDB rebuilds the whole table there instead.
MIGRATION_CONSTRAINTS: dict[str, tuple[str, ...]] = {
    "postgresql": (
        _widen_sessions_check(
            "ck_sessions_invocation_kind",
            "invocation_kind",
            ("agent", "play", "flow", "fanout", "show-play", "engine"),
            marker="engine",
        ),
        _widen_sessions_check(
            "ck_sessions_source_kind",
            "source_kind",
            ("live", "imported_fs", "imported_codex"),
            marker="imported_codex",
        ),
    ),
}


def _widen_to_bigint(table: str, columns: tuple[str, ...]) -> str:
    """A PostgreSQL statement that widens ``integer`` columns of ``table`` to ``bigint``.

    ``metadata.create_all`` declares these columns as bigint on PostgreSQL, but it skips a
    table that already exists, and the ADD COLUMN in ``MIGRATION_COLUMNS`` adds them as
    ``integer``. A store created before the declaration changed therefore refuses a value
    above 2,147,483,647 that SQLite accepts. The statement alters the table only while one of
    the columns is still ``integer``, so it is a no-op once applied and takes no lock on later
    opens.
    """
    names = ", ".join(f"'{column}'" for column in columns)
    alters = ", ".join(f"ALTER COLUMN {column} TYPE bigint" for column in columns)
    # Every interpolated part is a literal written in the table below.
    return f"""
DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
     WHERE table_schema = current_schema() AND table_name = '{table}'
       AND column_name IN ({names}) AND data_type = 'integer'
  ) THEN
    ALTER TABLE {table} {alters};
  END IF;
END $$;
"""  # noqa: S608


# Columns declared INTEGER on SQLite and BIGINT on PostgreSQL, by table. Every such
# column in schema_meta must be listed here, or a store created before it was widened
# keeps a 32-bit column on PostgreSQL.
BIGINT_COLUMNS: dict[str, tuple[str, ...]] = {
    "sessions": ("input_tokens", "output_tokens"),
    "schedules": ("budget_tokens",),
}

# Statements that widen an existing table's column types to the declared schema.
# SQLite is absent on purpose: its INTEGER already holds 64-bit values.
MIGRATION_COLUMN_TYPES: dict[str, tuple[str, ...]] = {
    "postgresql": tuple(
        _widen_to_bigint(table, columns) for table, columns in BIGINT_COLUMNS.items()
    ),
}
