# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""SQLAlchemy MetaData for every StateDB table — single source of truth for schema DDL."""

from __future__ import annotations

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    event,
    text,
)

metadata = MetaData()

# Token counts and token budgets can pass 2**31 - 1. SQLite's INTEGER already holds
# 64 bits; PostgreSQL's integer does not, so these columns are bigint there only and
# the SQLite DDL is unchanged. StateDB widens the same columns on an existing
# PostgreSQL store (schema_migrations.MIGRATION_COLUMN_TYPES).
_TOKEN_COUNT = Integer().with_variant(BigInteger(), "postgresql")

# schema_meta

schema_meta = Table(
    "schema_meta",
    metadata,
    Column("key", Text, primary_key=True),
    Column("value", Text, nullable=False),
)

# message_types

message_types = Table(
    "message_types",
    metadata,
    Column("type_id", Integer, primary_key=True),
    Column("lion_class", Text, nullable=False, unique=True),
)

# messages

messages = Table(
    "messages",
    metadata,
    Column("id", Text, primary_key=True),
    Column("created_at", Float, nullable=False),
    Column("node_metadata", JSON),
    Column("content", JSON, nullable=False),
    Column("embedding", LargeBinary),
    Column("sender", Text),
    Column("recipient", Text),
    Column("channel", Text),
    Column("role", Text, nullable=False),
    Column(
        "lion_class",
        Integer,
        ForeignKey("message_types.type_id"),
        nullable=False,
    ),
)

Index("idx_messages_role", messages.c.role)
Index("idx_messages_lion_class", messages.c.lion_class)
Index(
    "idx_messages_sender",
    messages.c.sender,
    sqlite_where=text("sender IS NOT NULL"),
    postgresql_where=text("sender IS NOT NULL"),
)
Index(
    "idx_messages_recipient",
    messages.c.recipient,
    sqlite_where=text("recipient IS NOT NULL"),
    postgresql_where=text("recipient IS NOT NULL"),
)
Index("idx_messages_created", messages.c.created_at)

# progressions

progressions = Table(
    "progressions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("created_at", Float, nullable=False),
    Column("collection", Text, nullable=False, server_default="[]"),
)

# projects

projects = Table(
    "projects",
    metadata,
    Column("name", Text, primary_key=True),
    Column("source", Text, nullable=False),
    Column("path", Text),
    Column("github", Text),
    Column("description", Text),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    Column("last_seen_at", Float),
)

Index("idx_projects_source", projects.c.source)
Index("idx_projects_updated", projects.c.updated_at)

# invocations
# Defined before sessions because sessions FK -> invocations.

invocations = Table(
    "invocations",
    metadata,
    Column("id", Text, primary_key=True),
    Column("skill", Text, nullable=False),
    Column("plugin", Text),
    Column("prompt", Text),
    Column("started_at", Float, nullable=False),
    Column("ended_at", Float),
    Column(
        "status",
        Text,
        CheckConstraint(
            "status IN ('running','completed','completed_empty','failed',"
            "'timed_out','aborted','cancelled')",
            name="ck_invocations_status",
        ),
        nullable=False,
        server_default="running",
    ),
    Column("session_count", Integer, nullable=False, server_default="0"),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    Column("node_metadata", JSON),
    # ADR-0057 denormalized reason columns.
    Column("status_reason_code", Text),
    Column("status_reason_summary", Text),
    Column("status_evidence_refs", JSON),
)

Index("idx_invocations_skill", invocations.c.skill)
Index("idx_invocations_status", invocations.c.status)
Index("idx_invocations_updated", invocations.c.updated_at)
Index(
    "idx_invocations_reaper",
    invocations.c.status,
    invocations.c.started_at,
    invocations.c.id,
)

# sessions

sessions = Table(
    "sessions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("cc_session_id", Text),
    # The CLI run this session belongs to, recorded at creation. Without it a
    # run_id cannot reach the lifecycle row, so nothing that writes only the
    # row (a kill, for one) is visible to a reader holding a run_id.
    Column("run_id", Text),
    Column("cli_worker_generation", Text),
    Column("created_at", Float, nullable=False),
    Column("node_metadata", JSON),
    Column("name", Text),
    Column("user_label", Text),
    Column("user", Text),
    Column("progression_id", Text, ForeignKey("progressions.id"), nullable=False),
    Column("first_msg_id", Text, ForeignKey("messages.id")),
    Column("last_msg_id", Text, ForeignKey("messages.id")),
    Column("updated_at", Float, nullable=False),
    # Provenance.
    Column("playbook_name", Text),
    Column("agent_name", Text),
    Column(
        "invocation_kind",
        Text,
        CheckConstraint(
            "invocation_kind IS NULL OR invocation_kind IN ('agent','play','flow','fanout','show-play','engine')",
            name="ck_sessions_invocation_kind",
        ),
    ),
    Column("show_topic", Text),
    Column("show_play_name", Text),
    Column("artifacts_path", Text),
    Column(
        "source_kind",
        Text,
        CheckConstraint(
            "source_kind IS NULL OR source_kind IN ('live','imported_fs','imported_codex')",
            name="ck_sessions_source_kind",
        ),
        server_default="live",
    ),
    # Lifecycle — no CHECK (ADR-0057: Python is source of truth).
    Column("status", Text),
    Column("started_at", Float),
    Column("ended_at", Float),
    # True only when migration/import evidence supplied an approximate end;
    # never interpret such a row as a measured wall-clock duration.
    Column("ended_at_is_approximate", Integer, nullable=False, server_default="0"),
    # Activity.
    Column("last_message_at", Float),
    # Phase.
    Column("current_phase", Text),
    # Skill invocation FK.
    Column("invocation_id", Text, ForeignKey("invocations.id")),
    Column("engine_preset_id", Text),
    # Provenance disclosure.
    Column("model", Text),
    Column("provider", Text),
    Column("effort", Text),
    Column("agent_hash", Text),
    # Project detection.
    Column("project", Text),
    Column("project_source", Text),
    # ADR-0057 denormalized reason columns.
    Column("status_reason_code", Text),
    Column("status_reason_summary", Text),
    Column("status_evidence_refs", JSON),
    # ADR-0064 artifact contract.
    Column("artifact_contract_json", JSON),
    Column("artifact_verification_json", JSON),
    # Run usage.
    Column("input_tokens", _TOKEN_COUNT),
    Column("output_tokens", _TOKEN_COUNT),
    Column("total_cost_usd", Float),
    Column("num_turns", Integer),
    Column("duration_ms", Float),
)

# first_msg_id / last_msg_id are child keys of messages(id): these serve the
# search sqlite runs when a message row is deleted, not any query.
Index("idx_sessions_first_msg_id", sessions.c.first_msg_id)
Index("idx_sessions_last_msg_id", sessions.c.last_msg_id)
Index("idx_sessions_progression_id", sessions.c.progression_id)
Index("idx_sessions_updated", sessions.c.updated_at)
Index(
    "idx_sessions_recent_visible",
    sessions.c.updated_at.asc(),
    sqlite_where=text(
        "node_metadata IS NULL OR NOT json_valid(node_metadata) "
        "OR json_extract(node_metadata, '$.engine_parent_run_id') IS NULL"
    ),
).ddl_if(dialect="sqlite")
Index("idx_sessions_status_updated", sessions.c.status, sessions.c.updated_at)
Index(
    "idx_sessions_status_last_msg",
    sessions.c.status,
    sessions.c.last_message_at,
    sqlite_where=text("status = 'running'"),
    postgresql_where=text("status = 'running'"),
)
Index(
    "idx_sessions_engine_preset_recent",
    sessions.c.engine_preset_id,
    sessions.c.created_at.desc(),
    sessions.c.id.desc(),
    sqlite_where=text("engine_preset_id IS NOT NULL"),
    postgresql_where=text("engine_preset_id IS NOT NULL"),
)
Index(
    "idx_sessions_invocation",
    sessions.c.invocation_id,
    sqlite_where=text("invocation_id IS NOT NULL"),
    postgresql_where=text("invocation_id IS NOT NULL"),
)
# The active snapshot reads one invocation's running children in creation order,
# once per poll. On the index above, sqlite matched only `status` and then built
# a temp b-tree to order the result, so every running session in the database was
# visited and sorted before a LIMIT could discard any of it: the work per poll
# tracked the whole table rather than the rows asked for. Carrying status and the
# sort columns lets that read seek straight to the invocation and stop at its
# limit.
#
# The narrower index above stays. It is a prefix of this one and so is redundant
# for planning, but removing it is a drop that existing databases would have to
# be migrated through, which is a separate change from this one.
Index(
    "idx_sessions_invocation_status_created",
    sessions.c.invocation_id,
    sessions.c.status,
    sessions.c.created_at,
    sessions.c.id,
    sqlite_where=text("invocation_id IS NOT NULL"),
    postgresql_where=text("invocation_id IS NOT NULL"),
)
Index(
    "idx_sessions_project",
    sessions.c.project,
    sqlite_where=text("project IS NOT NULL"),
    postgresql_where=text("project IS NOT NULL"),
)
Index(
    "idx_sessions_cc_session",
    sessions.c.cc_session_id,
    sqlite_where=text("cc_session_id IS NOT NULL"),
    postgresql_where=text("cc_session_id IS NOT NULL"),
)
Index(
    "idx_sessions_terminal_missing_end",
    sessions.c.id,
    sqlite_where=text(
        "ended_at IS NULL AND status IN "
        "('completed','completed_empty','failed','timed_out','aborted','cancelled')"
    ),
    postgresql_where=text(
        "ended_at IS NULL AND status IN "
        "('completed','completed_empty','failed','timed_out','aborted','cancelled')"
    ),
)

# CLI worker identities. Associations remain logical so retained evidence survives deletion.

cli_worker_spawns = Table(
    "cli_worker_spawns",
    metadata,
    Column("spawn_id", Text, primary_key=True, nullable=False),
    Column("session_id", Text, nullable=False),
    Column("generation_id", Text, nullable=False),
    Column("run_id", Text),
    Column("engine_run_id", Text),
    Column("branch_id", Text),
    Column("pid", Integer, nullable=False),
    Column("pgid", Integer, nullable=False),
    Column("pid_create_time", Float, nullable=False),
    Column("pid_host", Text, nullable=False),
    Column("pid_boot_time", Float, nullable=False),
    Column("process_identity_mode", Text, nullable=False),
    Column("recorded_at", Float, nullable=False),
    Column("confirmed_empty_at", Float),
    CheckConstraint("pid > 1 AND pgid = pid", name="ck_cli_worker_spawns_process_group"),
    CheckConstraint("process_identity_mode = 'local'", name="ck_cli_worker_spawns_identity_mode"),
)

Index(
    "idx_cli_worker_spawns_session",
    cli_worker_spawns.c.session_id,
    cli_worker_spawns.c.confirmed_empty_at,
    cli_worker_spawns.c.generation_id,
)

# interactive_sessions: a provider CLI run in a terminal under a name (ADR-0143). One row per
# session, relaunched in place by a resume; ``launch`` counts the launches so a write from an
# earlier one never lands on a later one.

interactive_sessions = Table(
    "interactive_sessions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("profile", Text),
    Column("provider", Text, nullable=False),
    Column("model", Text),
    Column("effort", Text),
    Column("account", Text),
    Column("codex_home", Text),
    Column("provider_session_id", Text),
    Column("cwd", Text, nullable=False),
    Column("terminal", Text, nullable=False),
    Column("holder_pid", Integer),
    Column("holder_started", Float),
    Column("pid", Integer),
    Column("pid_started", Float),
    Column("launch", Integer, nullable=False, server_default=text("1")),
    Column("started_at", Float, nullable=False),
    Column("ended_at", Float),
    Column("end_reason", Text),
    Column("exit_code", Integer),
    Column("accounts", Text, nullable=False, server_default=text("'[]'")),
    Column("updated_at", Float, nullable=False),
    CheckConstraint("provider IN ('claude_code','codex')", name="ck_interactive_sessions_provider"),
    CheckConstraint(
        "end_reason IS NULL OR end_reason IN ('exited','ended','found_dead','failed_to_start')",
        name="ck_interactive_sessions_end_reason",
    ),
)

Index(
    "idx_interactive_sessions_live_name",
    interactive_sessions.c.name,
    unique=True,
    sqlite_where=text("ended_at IS NULL"),
    postgresql_where=text("ended_at IS NULL"),
)
Index(
    "idx_interactive_sessions_live_terminal",
    interactive_sessions.c.terminal,
    unique=True,
    sqlite_where=text("ended_at IS NULL"),
    postgresql_where=text("ended_at IS NULL"),
)
Index(
    "idx_interactive_sessions_name",
    interactive_sessions.c.name,
    interactive_sessions.c.started_at,
)

# interactive_session_watches: a watch that wakes a session when messages arrive (ADR-0143
# D9), one row per session name and source: the watcher's claim, the cursor, a delivery in
# flight and the last pass's heartbeat.

interactive_session_watches = Table(
    "interactive_session_watches",
    metadata,
    Column("session", Text, primary_key=True),
    Column("source", Text, primary_key=True),
    Column("holder_pid", Integer),
    Column("holder_started", Float),
    Column("last_id", Text),
    Column("last_at", Text),
    Column("last_ids", Text, nullable=False, server_default=text("'[]'")),
    Column("intent", Text),
    Column("last_wake_at", Float),
    Column("heartbeat_at", Float),
    Column("heartbeat_result", Text),
    Column("heartbeat_delivered", Integer, nullable=False, server_default=text("0")),
    Column("last_error", Text),
    Column("updated_at", Float, nullable=False),
)

# interactive_session_notes: a session's loop note, one row per version (ADR-0143 D10).

interactive_session_notes = Table(
    "interactive_session_notes",
    metadata,
    Column("session", Text, primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("text", Text, nullable=False),
    Column("written_at", Float, nullable=False),
)

# branches

branches = Table(
    "branches",
    metadata,
    Column("id", Text, primary_key=True),
    Column("created_at", Float, nullable=False),
    Column("node_metadata", JSON),
    Column("user", Text),
    Column("name", Text),
    Column(
        "session_id",
        Text,
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("progression_id", Text, ForeignKey("progressions.id"), nullable=False),
    Column("system_msg_id", Text, ForeignKey("messages.id")),
    # Provenance disclosure.
    Column("model", Text),
    Column("provider", Text),
    Column("agent_name", Text),
    Column("status", Text),
    Column("started_at", Float),
    Column("ended_at", Float),
)

Index("idx_branches_session_created", branches.c.session_id, branches.c.created_at)
Index("idx_branches_system_msg_id", branches.c.system_msg_id)
Index("idx_branches_progression_id", branches.c.progression_id)

# definitions

definitions = Table(
    "definitions",
    metadata,
    Column("id", Text, primary_key=True),
    Column(
        "kind",
        Text,
        CheckConstraint("kind IN ('agent','playbook','skill')", name="ck_definitions_kind"),
        nullable=False,
    ),
    Column("name", Text, nullable=False),
    Column("path", Text, nullable=False),
    Column("content", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("message", Text),
)

Index("idx_def_kind_name", definitions.c.kind, definitions.c.name, definitions.c.version)
UniqueConstraint(
    definitions.c.kind, definitions.c.name, definitions.c.version, name="idx_def_unique_version"
)

# shows

shows = Table(
    "shows",
    metadata,
    Column("id", Text, primary_key=True),
    Column("topic", Text, nullable=False, unique=True),
    Column("goal", Text),
    Column("repo", Text),
    Column("base_branch", Text),
    Column("integration_branch", Text),
    Column(
        "status",
        Text,
        CheckConstraint(
            "status IN ('active','completed','aborted','imported')",
            name="ck_shows_status",
        ),
        nullable=False,
        server_default="active",
    ),
    Column("show_dir", Text, nullable=False),
    Column("status_source", Text, nullable=False, server_default="unknown"),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    # ADR-0057 denormalized reason columns.
    Column("status_reason_code", Text),
    Column("status_reason_summary", Text),
    Column("status_evidence_refs", JSON),
)

Index("idx_shows_topic", shows.c.topic)
Index("idx_shows_status", shows.c.status)
Index("idx_shows_updated", shows.c.updated_at)

# plays

plays = Table(
    "plays",
    metadata,
    Column("id", Text, primary_key=True),
    Column(
        "show_id",
        Text,
        ForeignKey("shows.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("name", Text, nullable=False),
    Column("playbook", Text),
    Column("effort", Text),
    Column(
        "status",
        Text,
        CheckConstraint(
            "status IN ('pending','prepared','running','running_complete',"
            "'gated','gate_failed','redoing','merged','escalated','blocked','aborted_after_finish')",
            name="ck_plays_status",
        ),
        nullable=False,
        server_default="pending",
    ),
    Column("attempt", Integer, nullable=False, server_default="1"),
    Column("session_id", Text, ForeignKey("sessions.id")),
    Column("started_at", Float),
    Column("ended_at", Float),
    Column("exit_code", Integer),
    Column("worktree", Text),
    Column("branch", Text),
    Column("merge_sha", Text),
    Column("merged_at", Float),
    Column("gate_passed", Integer),
    Column("gate_feedback", Text),
    Column("depends_on", JSON, server_default="[]"),
    Column("sort_order", Integer, nullable=False, server_default="0"),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    # ADR-0057 denormalized reason columns.
    Column("status_reason_code", Text),
    Column("status_reason_summary", Text),
    Column("status_evidence_refs", JSON),
)

Index("idx_plays_show", plays.c.show_id)
Index("idx_plays_status", plays.c.status)
Index("idx_plays_session", plays.c.session_id)
UniqueConstraint(plays.c.show_id, plays.c.name, name="idx_plays_show_name")

# teams

teams = Table(
    "teams",
    metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    Column("member_count", Integer, nullable=False, server_default="0"),
    Column("members", JSON, nullable=False, server_default="[]"),
    Column("node_metadata", JSON),
    Column(
        "status",
        Text,
        CheckConstraint("status IN ('active','archived')", name="ck_teams_status"),
        nullable=False,
        server_default="active",
    ),
    # ADR-0057 denormalized reason columns.
    Column("status_reason_code", Text),
    Column("status_reason_summary", Text),
    Column("status_evidence_refs", JSON),
)

Index("idx_teams_name", teams.c.name)
Index("idx_teams_updated", teams.c.updated_at)
Index("idx_teams_status", teams.c.status)

# team_messages

team_messages = Table(
    "team_messages",
    metadata,
    Column("id", Text, primary_key=True),
    Column(
        "team_id",
        Text,
        ForeignKey("teams.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("created_at", Float, nullable=False),
    Column("sender", Text, nullable=False),
    Column("recipient", Text, nullable=False, server_default="all"),
    Column("content", Text, nullable=False),
    Column("summary", Text),
    Column("read_by", JSON, nullable=False, server_default="[]"),
    Column("session_id", Text, ForeignKey("sessions.id")),
)

Index("idx_team_msgs_team", team_messages.c.team_id)
Index("idx_team_msgs_created", team_messages.c.created_at)
Index(
    "idx_team_msgs_session",
    team_messages.c.session_id,
    sqlite_where=text("session_id IS NOT NULL"),
    postgresql_where=text("session_id IS NOT NULL"),
)

# schedules

schedules = Table(
    "schedules",
    metadata,
    Column("id", Text, primary_key=True),
    Column("name", Text, nullable=False, unique=True),
    Column("description", Text),
    Column(
        "enabled",
        Integer,
        CheckConstraint("enabled IN (0,1)", name="ck_schedules_enabled"),
        nullable=False,
        server_default="1",
    ),
    Column(
        "trigger_type",
        Text,
        CheckConstraint(
            "trigger_type IN ('cron','interval','github_poll','at')",
            name="ck_schedules_trigger_type",
        ),
        nullable=False,
    ),
    Column("cron_expr", Text),
    Column("interval_sec", Integer),
    Column("github_repo", Text),
    Column("github_filter", JSON),
    Column("github_cursor", Text),
    Column("poll_interval_sec", Integer),
    Column(
        "action_kind",
        Text,
        CheckConstraint(
            "action_kind IN ('agent','flow','fanout','play','flow_yaml','command')",
            name="ck_schedules_action_kind",
        ),
        nullable=False,
    ),
    Column("action_model", Text),
    Column("action_prompt", Text),
    Column("action_agent", Text),
    Column("action_playbook", Text),
    Column("action_flow_yaml", Text),
    Column("action_project", Text),
    # ADR-0070 delta 1: persisted per-schedule execution root, captured once
    # at creation (see schema.sql for the fuller comment).
    Column("action_cwd", Text),
    Column("action_extra_args", JSON, server_default="[]"),
    # Allow-listed executable + templated argv for the
    # 'command' action kind (see schema.sql for the fuller comment).
    Column("action_command", Text),
    Column("action_command_args", JSON, server_default="[]"),
    Column("on_success", JSON),
    Column("on_fail", JSON),
    Column("last_fired_at", Float),
    Column("next_fire_at", Float),
    Column(
        "missed_fire_policy",
        Text,
        CheckConstraint(
            "missed_fire_policy IN ('skip','run_once')",
            name="ck_schedules_missed_fire_policy",
        ),
        nullable=False,
        server_default="skip",
    ),
    Column(
        "overlap_policy",
        Text,
        CheckConstraint(
            "overlap_policy IN ('skip','allow')",
            name="ck_schedules_overlap_policy",
        ),
        nullable=False,
        server_default="skip",
    ),
    # One-shot / bounded-run semantics: NULL means unlimited (see
    # schema.sql for the fuller comment on how the engine counts runs).
    Column("max_runs", Integer),
    # Cumulative spend budget: NULL means unlimited (see schema.sql).
    Column("budget_usd", Float),
    Column("budget_tokens", _TOKEN_COUNT),
    # Rolling-window fire cap: NULL means unlimited (see schema.sql).
    Column("rate_limit", JSON),
    Column("project", Text),
    # Metric threshold alerts config + breach/evaluation watermarks; see schema.sql.
    Column("threshold_config", JSON),
    Column("last_alert_at", Float),
    Column("last_evaluated_at", Float),
    # Observer self-health (github_poll poller); see schema.sql.
    Column("last_healthy_poll_at", Float),
    Column("poller_consecutive_401", Integer, nullable=False, server_default="0"),
    # Settled capped reads without dispatch or an engine-held batch; see schema.sql.
    Column("poller_consecutive_cap_no_dispatch", Integer, nullable=False, server_default="0"),
    Column("poller_last_capped_page_limit", Integer),
    Column("poller_target_generation", Integer, nullable=False, server_default="0"),
    # Bounded retry for a pre-dispatch refusal; see schema.sql.
    Column("predispatch_refusal_event", Text),
    Column("predispatch_refusal_count", Integer, nullable=False, server_default="0"),
    # Declarative ScheduleSet layer: versioned document identity, resolved
    # target/trigger snapshot + digest, and set ownership. NULL on every row
    # created before this layer (legacy) or by an unmanaged quick-create.
    Column("spec_version", Text),
    Column(
        "managed_by",
        Text,
        CheckConstraint(
            "managed_by IS NULL OR managed_by IN ('cli','declaration')",
            name="ck_schedules_managed_by",
        ),
    ),
    Column("owner_key", Text),
    Column("authored_spec", JSON),
    Column("resolved_target", JSON),
    Column("resolved_digest", Text),
    Column("resolved_timezone", Text),
    # The zone this schedule's cron was last resolved in, and its provenance
    # (declared / configured default / UTC fallback). Recorded by the
    # scheduler at resolve time; never read back when resolving.
    Column("effective_timezone", Text),
    Column("effective_timezone_source", Text),
    # Terminal notification: registers the existing run terminal-callback
    # machinery on the spawned invocation, filtered to notify_on. NULL means
    # no callback.
    Column("notify_on", JSON),
    Column("notify_command", Text),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
)

Index(
    "idx_schedules_enabled",
    schedules.c.enabled,
    schedules.c.next_fire_at,
    sqlite_where=text("enabled = 1"),
    postgresql_where=text("enabled = 1"),
)
Index("idx_schedules_name", schedules.c.name)
Index(
    "idx_schedules_project",
    schedules.c.project,
    sqlite_where=text("project IS NOT NULL"),
    postgresql_where=text("project IS NOT NULL"),
)
Index(
    "idx_schedules_owner_key",
    schedules.c.owner_key,
    sqlite_where=text("owner_key IS NOT NULL"),
    postgresql_where=text("owner_key IS NOT NULL"),
)

# schedule_runs
# ADR-0071 D2: generalized task-application entity, schedule_id nullable.

schedule_runs = Table(
    "schedule_runs",
    metadata,
    Column("id", Text, primary_key=True),
    Column(
        "schedule_id",
        Text,
        ForeignKey("schedules.id", ondelete="CASCADE"),
    ),
    Column("invocation_id", Text, ForeignKey("invocations.id")),
    Column("trigger_context", JSON, nullable=False),
    Column("action_kind", Text, nullable=False),
    Column("action_args", JSON, nullable=False),
    Column(
        "status",
        Text,
        CheckConstraint(
            "status IN ('queued','waiting_dependency','running','retry_wait',"
            "'completed','failed','timed_out','skipped','cancelled')",
            name="ck_schedule_runs_status",
        ),
        nullable=False,
        server_default="running",
    ),
    Column("exit_code", Integer),
    Column("chain_parent_id", Text, ForeignKey("schedule_runs.id")),
    Column("chain_depth", Integer, nullable=False, server_default="0"),
    Column("fired_at", Float, nullable=False),
    Column("ended_at", Float),
    Column("error_detail", Text),
    Column("created_at", Float, nullable=False),
    # ADR-0057.
    Column("updated_at", Float),
    Column("status_reason_code", Text),
    Column("status_reason_summary", Text),
    Column("status_evidence_refs", JSON),
    # ADR-0071 D2 / ADR-0071: durable queue columns.
    Column("queued_at", Float),
    Column("leased_by", Text),
    Column("lease_expires_at", Float),
    Column("concurrency_key", Text),
    # ADR-0071 D4: bounds the lease-expiry recovery loop (worker.py's reaper).
    Column("lease_attempts", Integer, nullable=False, server_default="0"),
    # ADR-0071 D2: task-application provenance (seam into ADR-0073).
    Column("required_capabilities", JSON),
    Column("execution_target", Text),
    Column("library_ref", Text),
    Column("library_content_hash", Text),
    # Delivery-contract marker; see schema.sql.
    Column("dispatched_at", Float),
    # Nullable sidecar metadata blob for resuming a run, shaped like an
    # Element.to_dict(mode="db") payload. NULL means no resume state has
    # been captured for this run.
    Column("resume_packet", JSON),
    # What became of the result notice of a github run whose filter sets
    # notify; see schema.sql.
    Column("notice", JSON),
)

Index("idx_sched_runs_schedule", schedule_runs.c.schedule_id, schedule_runs.c.fired_at)
Index(
    "idx_sched_runs_status",
    schedule_runs.c.status,
    sqlite_where=text("status = 'running'"),
    postgresql_where=text("status = 'running'"),
)
Index(
    "idx_sched_runs_invocation",
    schedule_runs.c.invocation_id,
    sqlite_where=text("invocation_id IS NOT NULL"),
    postgresql_where=text("invocation_id IS NOT NULL"),
)
# Pruning a run clears chain_parent_id on the runs that point at it; this index
# lets that UPDATE seek the matching rows instead of scanning schedule_runs.
Index(
    "idx_sched_runs_chain_parent",
    schedule_runs.c.chain_parent_id,
    sqlite_where=text("chain_parent_id IS NOT NULL"),
    postgresql_where=text("chain_parent_id IS NOT NULL"),
)
Index(
    "idx_schedule_runs_queue",
    schedule_runs.c.status,
    schedule_runs.c.queued_at,
    sqlite_where=text("status IN ('queued', 'retry_wait')"),
    postgresql_where=text("status IN ('queued', 'retry_wait')"),
)
Index(
    "idx_schedule_runs_concurrency",
    schedule_runs.c.concurrency_key,
    schedule_runs.c.status,
    sqlite_where=text("status IN ('queued', 'running', 'retry_wait')"),
    postgresql_where=text("status IN ('queued', 'running', 'retry_wait')"),
)

# schedule_result_heads
# First sight of each pull request head for a result_within schedule; see schema.sql.

schedule_result_heads = Table(
    "schedule_result_heads",
    metadata,
    Column(
        "schedule_id",
        Text,
        ForeignKey("schedules.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("repo", Text, primary_key=True),
    Column("pr_number", Integer, primary_key=True),
    Column("head_sha", Text, primary_key=True),
    Column("first_seen_at", Float, nullable=False),
    Column("alerted_at", Float),
    Column("settled_at", Float),
)

# workers
# ADR-0071 D5: capability-matching worker registry.

workers = Table(
    "workers",
    metadata,
    Column("worker_id", Text, primary_key=True),
    Column("advertised_capabilities", JSON, nullable=False, server_default="[]"),
    Column("execution_targets", JSON, nullable=False, server_default="[]"),
    Column("last_heartbeat_at", Float, nullable=False),
    Column("leased_run_id", Text, ForeignKey("schedule_runs.id")),
)

Index("idx_workers_heartbeat", workers.c.last_heartbeat_at)

# admin_events

admin_events = Table(
    "admin_events",
    metadata,
    Column("id", Text, primary_key=True),
    Column("created_at", Float, nullable=False),
    Column("action", Text, nullable=False),
    Column("target_id", Text),
    Column("details", JSON, nullable=False),
    Column("actor", Text, nullable=False, server_default="admin"),
)

Index("idx_admin_events_created", admin_events.c.created_at)
Index("idx_admin_events_action", admin_events.c.action)
Index(
    "idx_admin_events_target",
    admin_events.c.target_id,
    sqlite_where=text("target_id IS NOT NULL"),
    postgresql_where=text("target_id IS NOT NULL"),
)

# artifacts

artifacts = Table(
    "artifacts",
    metadata,
    Column("id", Text, primary_key=True),
    Column("invocation_id", Text, ForeignKey("invocations.id", ondelete="CASCADE")),
    Column("session_id", Text, ForeignKey("sessions.id")),
    Column("created_at", Float, nullable=False),
    # Nullable here (unlike schema.sql's server_default) because ALTER TABLE
    # rejects expression defaults; the insert path always sets it explicitly.
    Column("updated_at", Float, nullable=False),
    Column("kind", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("content", JSON, nullable=False),
    Column("file_path", Text),
)

# Natural-key partial unique indexes (four shapes — see schema.sql comment).
Index(
    "idx_artifacts_natural_key_inv_only",
    artifacts.c.invocation_id,
    artifacts.c.kind,
    artifacts.c.name,
    unique=True,
    sqlite_where=text("invocation_id IS NOT NULL AND session_id IS NULL"),
    postgresql_where=text("invocation_id IS NOT NULL AND session_id IS NULL"),
)
Index(
    "idx_artifacts_natural_key_ses_only",
    artifacts.c.session_id,
    artifacts.c.kind,
    artifacts.c.name,
    unique=True,
    sqlite_where=text("session_id IS NOT NULL AND invocation_id IS NULL"),
    postgresql_where=text("session_id IS NOT NULL AND invocation_id IS NULL"),
)
Index(
    "idx_artifacts_natural_key_both",
    artifacts.c.invocation_id,
    artifacts.c.session_id,
    artifacts.c.kind,
    artifacts.c.name,
    unique=True,
    sqlite_where=text("invocation_id IS NOT NULL AND session_id IS NOT NULL"),
    postgresql_where=text("invocation_id IS NOT NULL AND session_id IS NOT NULL"),
)
Index(
    "idx_artifacts_natural_key_unattached",
    artifacts.c.kind,
    artifacts.c.name,
    unique=True,
    sqlite_where=text("invocation_id IS NULL AND session_id IS NULL"),
    postgresql_where=text("invocation_id IS NULL AND session_id IS NULL"),
)
Index(
    "idx_artifacts_invocation",
    artifacts.c.invocation_id,
    sqlite_where=text("invocation_id IS NOT NULL"),
    postgresql_where=text("invocation_id IS NOT NULL"),
)
Index(
    "idx_artifacts_session",
    artifacts.c.session_id,
    sqlite_where=text("session_id IS NOT NULL"),
    postgresql_where=text("session_id IS NOT NULL"),
)
Index("idx_artifacts_kind", artifacts.c.kind)
Index("idx_artifacts_created", artifacts.c.created_at)
Index(
    "idx_artifacts_invocation_time",
    artifacts.c.invocation_id,
    artifacts.c.created_at,
    sqlite_where=text("invocation_id IS NOT NULL"),
    postgresql_where=text("invocation_id IS NOT NULL"),
)
Index(
    "idx_artifacts_session_time",
    artifacts.c.session_id,
    artifacts.c.created_at,
    sqlite_where=text("session_id IS NOT NULL"),
    postgresql_where=text("session_id IS NOT NULL"),
)

# status_transitions

status_transitions = Table(
    "status_transitions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("entity_type", Text, nullable=False),
    Column("entity_id", Text, nullable=False),
    Column("previous_status", Text),
    Column("status", Text, nullable=False),
    Column("reason_code", Text, nullable=False),
    Column("reason_summary", Text),
    Column("evidence_refs", JSON),
    Column("source", Text, nullable=False),
    Column("actor", Text),
    Column("created_at", Float, nullable=False),
    Column("metadata", JSON),
    Column("delivery_eligible", Boolean),
)

Index(
    "idx_status_transitions_entity",
    status_transitions.c.entity_type,
    status_transitions.c.entity_id,
    status_transitions.c.created_at,
)
Index(
    "idx_status_transitions_reason",
    status_transitions.c.reason_code,
    status_transitions.c.created_at,
)
Index("idx_status_transitions_created", status_transitions.c.created_at)
Index(
    "idx_status_transitions_unclassified",
    status_transitions.c.id,
    sqlite_where=text("delivery_eligible IS NULL"),
    postgresql_where=text("delivery_eligible IS NULL"),
)
Index(
    "idx_status_transitions_eligible_order",
    status_transitions.c.created_at,
    status_transitions.c.id,
    sqlite_where=text("delivery_eligible IS TRUE"),
    postgresql_where=text("delivery_eligible IS TRUE"),
)

# terminal_consumers

terminal_consumers = Table(
    "terminal_consumers",
    metadata,
    Column("name", Text, primary_key=True),
    Column("registered_at", Float, nullable=False),
    Column("retired_at", Float),
)

# terminal_deliveries
# Reconciliation-consumer acknowledgment ledger; see
# lionagi/state/lifecycle/deliveries.py and docs/internals/runtime.md.

terminal_deliveries = Table(
    "terminal_deliveries",
    metadata,
    Column("transition_id", Text, ForeignKey("status_transitions.id"), primary_key=True),
    Column("consumer", Text, primary_key=True),
    Column("acked_at", Float, nullable=False),
)

Index(
    "idx_terminal_deliveries_consumer",
    terminal_deliveries.c.consumer,
    terminal_deliveries.c.acked_at,
)

# session_signals

session_signals = Table(
    "session_signals",
    metadata,
    Column("id", Text, primary_key=True),
    Column(
        "session_id",
        Text,
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("seq", Integer, nullable=False),
    Column("kind", Text, nullable=False),
    Column("op_id", Text, nullable=False, server_default=""),
    Column("ts", Float, nullable=False),
    Column("payload", JSON, nullable=False, server_default="{}"),
)

UniqueConstraint(
    session_signals.c.session_id, session_signals.c.seq, name="idx_session_signals_seq"
)
Index("idx_session_signals_session_ts", session_signals.c.session_id, session_signals.c.ts)

# engine_runs

engine_runs = Table(
    "engine_runs",
    metadata,
    Column("id", Text, primary_key=True),
    Column("kind", Text, nullable=False),
    Column("spec_json", JSON, nullable=False),
    Column(
        "status",
        Text,
        CheckConstraint(
            "status IN ('running','completed','failed','cancelled')",
            name="ck_engine_runs_status",
        ),
        nullable=False,
        server_default="running",
    ),
    Column("started_at", Float, nullable=False),
    Column("ended_at", Float),
    Column("session_id", Text, ForeignKey("sessions.id", ondelete="SET NULL")),
    Column("invocation_id", Text, ForeignKey("invocations.id", ondelete="SET NULL")),
    Column("signal_session_id", Text, ForeignKey("sessions.id", ondelete="SET NULL")),
    Column("parent_session_id", Text, ForeignKey("sessions.id", ondelete="SET NULL")),
    Column("outcome_json", JSON),
    Column("export_dir", Text),
    Column("error", Text),
)

Index("idx_engine_runs_kind", engine_runs.c.kind)
Index("idx_engine_runs_status", engine_runs.c.status)
Index("idx_engine_runs_started", engine_runs.c.started_at)
Index("idx_engine_runs_started_id", engine_runs.c.started_at.desc(), engine_runs.c.id.desc())
Index(
    "idx_engine_runs_session",
    engine_runs.c.session_id,
    sqlite_where=text("session_id IS NOT NULL"),
    postgresql_where=text("session_id IS NOT NULL"),
)
Index(
    "idx_engine_runs_invocation",
    engine_runs.c.invocation_id,
    sqlite_where=text("invocation_id IS NOT NULL"),
    postgresql_where=text("invocation_id IS NOT NULL"),
)
Index(
    "idx_engine_runs_signal_session",
    engine_runs.c.signal_session_id,
    sqlite_where=text("signal_session_id IS NOT NULL"),
    postgresql_where=text("signal_session_id IS NOT NULL"),
)
Index(
    "idx_engine_runs_parent_session",
    engine_runs.c.parent_session_id,
    sqlite_where=text("parent_session_id IS NOT NULL"),
    postgresql_where=text("parent_session_id IS NOT NULL"),
)

# engine_defs

_ENGINE_DEF_IDENTITY_EXPRESSION = "typeof(id) = 'text' AND typeof(kind) = 'text'"
_ENGINE_DEF_IDENTITY_CHECK = "ck_engine_defs_text_identity"
_engine_def_identity_check = CheckConstraint(
    _ENGINE_DEF_IDENTITY_EXPRESSION, name=_ENGINE_DEF_IDENTITY_CHECK
)


@event.listens_for(_engine_def_identity_check, "after_parent_attach", propagate=True)
def _restrict_engine_identity_check_to_sqlite(constraint: CheckConstraint, _table: Table) -> None:
    # Table.to_metadata() copies constraint listeners but drops a directly attached ddl_if.
    constraint.ddl_if(dialect="sqlite")


engine_defs = Table(
    "engine_defs",
    metadata,
    Column("id", Text, primary_key=True, nullable=False),
    Column("name", Text, nullable=False, unique=True),
    Column("kind", Text, nullable=False),
    Column("model", Text),
    Column("max_depth", Integer),
    Column("max_agents", Integer),
    Column("options", JSON),
    Column("description", Text),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    _engine_def_identity_check,
)

Index("idx_engine_defs_name", engine_defs.c.name)
Index("idx_engine_defs_kind", engine_defs.c.kind)
Index("idx_engine_defs_updated", engine_defs.c.updated_at)

# Logical workflow identities and their immutable, canonical graph revisions.
workflow_defs = Table(
    "workflow_defs",
    metadata,
    Column("id", Text, primary_key=True),
    Column("namespace", Text, nullable=False, server_default=""),
    Column("name", Text, nullable=False),
    Column("description", Text),
    Column("head_revision_id", Text, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    Column("deleted_at", Float),
)
Index(
    "idx_workflow_defs_live_name",
    workflow_defs.c.namespace,
    workflow_defs.c.name,
    unique=True,
    sqlite_where=text("deleted_at IS NULL"),
    postgresql_where=text("deleted_at IS NULL"),
)
Index("idx_workflow_defs_updated", workflow_defs.c.updated_at)

workflow_revisions = Table(
    "workflow_revisions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("workflow_def_id", Text, ForeignKey("workflow_defs.id"), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("spec_json", Text, nullable=False),
    Column("content_hash", Text, nullable=False),
    Column("source_kind", Text),
    Column("source_session_id", Text),
    Column("source_playbook_name", Text),
    Column("source_plan_hash", Text),
    Column("message", Text),
    Column("created_at", Float, nullable=False),
    UniqueConstraint("workflow_def_id", "revision"),
)
Index(
    "idx_workflow_revisions_hash",
    workflow_revisions.c.workflow_def_id,
    workflow_revisions.c.content_hash,
    workflow_revisions.c.revision,
)

# session_controls -- live-control transport
# One row per operator control verb queued against a live session, polled by
# `cli/orchestrate/flow.py`'s `_execute_dag`; see docs/internals/runtime.md
# for the verb-classed apply/stamp ordering.

session_controls = Table(
    "session_controls",
    metadata,
    Column("id", Text, primary_key=True),
    Column(
        "session_id",
        Text,
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "verb",
        Text,
        CheckConstraint(
            "verb IN ('pause','resume','message','stop')",
            name="ck_session_controls_verb",
        ),
        nullable=False,
    ),
    Column("payload", JSON),
    Column("created_at", Float, nullable=False),
    # NULL until the poller consumes the row.
    Column("applied_at", Float),
    # NULL until a consumer claims the row; written with the 'applying:<owner>'
    # result so a wedged claim can be judged where it is seen.
    Column("claimed_at", Float),
    # 'applying[:<owner>]' (message verb, mid-apply) | 'applied' |
    # 'rejected:<reason>'.
    Column("result", Text),
)

Index(
    "idx_session_controls_pending",
    session_controls.c.session_id,
    session_controls.c.applied_at,
    sqlite_where=text("applied_at IS NULL"),
    postgresql_where=text("applied_at IS NULL"),
)

# dispatch_outbox -- durable dispatch outbox
# Producer-driven at-least-once delivery; the scheduler tick re-attempts
# until success, backoff exhaustion, or max_attempts.

dispatch_outbox = Table(
    "dispatch_outbox",
    metadata,
    Column("id", Text, primary_key=True),
    Column("kind", Text, nullable=False),
    Column("deliver_to", Text, nullable=False),
    Column("payload", JSON, nullable=False),
    Column("dedup_key", Text),
    Column(
        "status",
        Text,
        CheckConstraint(
            "status IN ('pending','delivering','delivered','acked','dead_letter','expired')",
            name="ck_dispatch_outbox_status",
        ),
        nullable=False,
        server_default="pending",
    ),
    Column("attempt", Integer, nullable=False, server_default="0"),
    Column("max_attempts", Integer, nullable=False, server_default="8"),
    Column("next_attempt_at", Float, nullable=False),
    Column("ack_required", Integer, nullable=False, server_default="0"),
    Column("ack_token", Text),
    Column("session_id", Text, ForeignKey("sessions.id")),
    Column("schedule_run_id", Text, ForeignKey("schedule_runs.id")),
    Column("last_error", Text),
    Column("created_at", Float, nullable=False),
    Column("expires_at", Float),
    Column("updated_at", Float),
)

Index(
    "idx_dispatch_outbox_dedup",
    dispatch_outbox.c.dedup_key,
    unique=True,
    sqlite_where=text("dedup_key IS NOT NULL"),
    postgresql_where=text("dedup_key IS NOT NULL"),
)
Index(
    "idx_dispatch_outbox_due",
    dispatch_outbox.c.status,
    dispatch_outbox.c.next_attempt_at,
    sqlite_where=text("status IN ('pending', 'delivering')"),
    postgresql_where=text("status IN ('pending', 'delivering')"),
)
# Pruning a run clears schedule_run_id on the dispatches that point at it; this
# index lets that UPDATE seek the matching rows instead of scanning the outbox.
Index(
    "idx_dispatch_outbox_schedule_run",
    dispatch_outbox.c.schedule_run_id,
    sqlite_where=text("schedule_run_id IS NOT NULL"),
    postgresql_where=text("schedule_run_id IS NOT NULL"),
)
# Pruning a session clears session_id on its dispatches the same way.
Index(
    "idx_dispatch_outbox_session",
    dispatch_outbox.c.session_id,
    sqlite_where=text("session_id IS NOT NULL"),
    postgresql_where=text("session_id IS NOT NULL"),
)
# The dispatch list reads the newest rows first; this index hands a bounded list
# its rows in that order, so the list does not sort the whole outbox.
Index(
    "idx_dispatch_outbox_created",
    dispatch_outbox.c.created_at.desc(),
    dispatch_outbox.c.id,
)

# run_tags
# Free-form review labels on a run (session); kept in canonical metadata (not
# only schema.sql) so create_all builds it consistently on every backend.

run_tags = Table(
    "run_tags",
    metadata,
    Column(
        "session_id",
        Text,
        ForeignKey("sessions.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("tag", Text, primary_key=True),
    Column("created_at", Float, nullable=False),
)

# approvals -- studio operator permission ledger
# Server-side confirm-flow: proposed, granted/denied, consumed exactly once.

approvals = Table(
    "approvals",
    metadata,
    Column("id", Text, primary_key=True),
    Column("action_kind", Text, nullable=False),
    Column("params_hash", Text, nullable=False),
    Column("session_id", Text, ForeignKey("sessions.id")),
    Column(
        "status",
        Text,
        CheckConstraint(
            "status IN ('pending','granted','consumed','expired','denied')",
            name="ck_approvals_status",
        ),
        nullable=False,
        server_default="pending",
    ),
    Column("proposed_at", Float, nullable=False),
    Column("granted_at", Float),
    Column("consumed_at", Float),
    Column("expires_at", Float, nullable=False),
    # Who granted or denied it: a verified decision capability's principal or the credential.
    Column("decision_principal_id", Text),
    Column("decision_epoch", Text),
    Column("decision_method", Text),
    Column("decision_origin", Text),
    Column("decision_scope", Text),
)

Index(
    "idx_approvals_status",
    approvals.c.status,
    sqlite_where=text("status IN ('pending', 'granted')"),
    postgresql_where=text("status IN ('pending', 'granted')"),
)
Index(
    "idx_approvals_session",
    approvals.c.session_id,
    sqlite_where=text("session_id IS NOT NULL"),
    postgresql_where=text("session_id IS NOT NULL"),
)

# approval_evidence -- hash-chained audit trail on the approval ledger
# Append-only, same transaction as the approvals status change; see schema.sql.

approval_evidence = Table(
    "approval_evidence",
    metadata,
    Column("id", Text, primary_key=True),
    Column("sequence", Integer, nullable=False),
    Column(
        "event_type",
        Text,
        CheckConstraint(
            "event_type IN ('proposed','granted','denied','consumed','expired')",
            name="ck_approval_evidence_event_type",
        ),
        nullable=False,
    ),
    Column("approval_id", Text, ForeignKey("approvals.id"), nullable=False),
    Column("action_kind", Text, nullable=False),
    Column("status_from", Text),
    Column("status_to", Text, nullable=False),
    Column("params_hash", Text, nullable=False),
    Column("justification_class", Text),
    Column("justification_reason", Text),
    Column("created_at", Float, nullable=False),
    Column("content_hash", Text, nullable=False),
    Column("previous_hash", Text, nullable=False),
    Column("chain_hash", Text, nullable=False),
    Column("hmac_sig", Text),
    Column("decision_principal_id", Text),
    Column("decision_epoch", Text),
    Column("decision_method", Text),
    Column("decision_origin", Text),
    Column("decision_scope", Text),
)

Index(
    "idx_approval_evidence_sequence",
    approval_evidence.c.sequence,
    unique=True,
)
Index(
    "idx_approval_evidence_approval",
    approval_evidence.c.approval_id,
)

Index("idx_run_tags_tag", run_tags.c.tag)

# attention_dispositions -- Studio needs-attention discharge lifecycle
# One row per derived attention item (item_id == "run:<id>" | "inv:<id>" |
# "sched:<id>", the id boardReducer.buildAttentionItems already builds).
# Records what an operator decided about seeing a condition; the source
# run/invocation/schedule status is never written here. See attention.py.

attention_dispositions = Table(
    "attention_dispositions",
    metadata,
    Column("item_id", Text, primary_key=True),
    Column(
        "state",
        Text,
        CheckConstraint(
            "state IN ('acknowledged','resolved','expected','snoozed')",
            name="ck_attention_dispositions_state",
        ),
        nullable=False,
    ),
    Column("note", Text),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    Column("expires_at", Float),
    Column("actor", Text, nullable=False),
    Column("source_status", Text, nullable=False),
    Column("revision", Integer, nullable=False, server_default="1"),
)

# attention_disposition_revisions -- per-item_id revision ledger
# Survives a DELETE of the disposition row itself so a PUT that recreates
# item_id afterward can still be fenced against the last operation --
# without this, a delayed replay of an earlier PUT could resurrect a
# disposition after DELETE removed it. See attention.py upsert_disposition.

attention_disposition_revisions = Table(
    "attention_disposition_revisions",
    metadata,
    Column("item_id", Text, primary_key=True),
    Column("revision", Integer, nullable=False),
)

# attention_disposition_history -- append-only discharge ledger

attention_disposition_history = Table(
    "attention_disposition_history",
    metadata,
    Column("id", Text, primary_key=True),
    Column("item_id", Text, nullable=False),
    # Global monotonic append order -- created_at alone can tie under
    # concurrent writers, which would let equal-timestamp rows land in
    # either order on read. See approval_evidence.sequence for the pattern.
    Column("sequence", Integer, nullable=False),
    Column("prior_state", Text),
    # 'acknowledged' | 'resolved' | 'expected' | 'snoozed' | 'open' (undo/delete).
    Column("new_state", Text, nullable=False),
    Column("note", Text),
    Column("actor", Text, nullable=False),
    Column("source_status", Text),
    Column("created_at", Float, nullable=False),
)

Index(
    "idx_attention_disposition_history_item",
    attention_disposition_history.c.item_id,
    attention_disposition_history.c.created_at,
)
Index(
    "idx_attention_disposition_history_sequence",
    attention_disposition_history.c.sequence,
    unique=True,
)
