# Durable Operations

LionAGI records CLI work locally so a terminal closing does not erase the run's
identity, branch state, or recovery data.

## Start a background flow

`--background` requires an explicit artifact directory:

```bash
li o flow codex \
  "Audit this repository and produce a prioritized report." \
  --cwd . --max-ops 6 --background --save ./lion-results/background-audit
```

The launcher prints the child PID, a session ID suitable for `li monitor`, and
the path to `flow.log`. Save the session ID for the commands below.

```bash
SESSION_ID=<session-id-from-launch>
```

## Observe current work

List active and recent entities:

```bash
li monitor --watch
```

Drill into one session or query the control-plane status:

```bash
li monitor "$SESSION_ID"
li o ctl status "$SESSION_ID"
```

The monitor reads LionAGI's state database; it does not infer health from a
log file. Use `flow.log` for detailed process output, not as the source of
lifecycle truth.

## Pause, resume, and steer a live flow

Control commands apply to running flow and playbook sessions:

```bash
li o ctl pause "$SESSION_ID"
li o ctl status "$SESSION_ID"
li o ctl resume "$SESSION_ID"
li o ctl msg "$SESSION_ID" "Prioritize evidence from the failing tests."
```

These commands enqueue controls; the live flow applies them at its next poll
or operation boundary. `msg` adds context for operations that have not yet
rendered their instructions. It does not rewrite an operation already running.

## Understand local state and artifacts

Each CLI run owns a state directory:

```text
~/.lionagi/runs/<run-id>/
├── run.json
├── checkpoint.json
├── branches/
└── stream/
```

`run.json` records the state and artifact roots, the resolved execution `cwd`,
and MCP discovery provenance (`mcp_config_source` is explicitly `null` when no
source file was selected). A failed run launched with `li agent` also records
`error`, the reason for that run's failure, so a provider's refusal can be told
apart from a crash without opening the state store. Operator runs record their
failure reason on the Operator turn instead. If the state store cannot confirm a
terminal write, the turn names the Session and its last observed status. A new
turn on that conversation reports a conflict while the Session is still running.
The conversation can resume after the Session reaches a terminal status.
`branches/` contains resumable branch snapshots. `checkpoint.json` records flow progress.
When `--save DIR` is present, worker and synthesis artifacts go to that
directory; otherwise they live below the run's own `artifacts/` directory.

## Resume after a process stops

Resume a single agent conversation with the branch ID printed by `li agent`:

```bash
li agent -r <branch-id> "Continue from the saved context and finish."
```

Resume a checkpointed flow with a run, session, invocation, or play ID:

```bash
li o flow --resume <run-or-session-id>
```

Flow resume replays the persisted plan and ignores new model, prompt, and
playbook flags. It is different from `li o ctl resume`, which only releases a
pause gate in a process that is still running.

This version reads version 1 and 2 checkpoints. Resume refuses a checkpoint
with an unsupported or ambiguous version instead of treating an incomplete
snapshot as the full run. Studio reports the same condition during preflight;
MCP run detail reports that detail is unavailable.

Version 1 recovery cannot reconstruct a predecessor's full conversation for a
pending operation that requested inherited context. LionAGI refuses that case
by default. `--allow-degraded-context` opts into running such an operation with
empty predecessor conversation state; use it only when that loss is acceptable.

A checkpoint that recorded any operation as failed is also refused by default.
Replaying a failed operation as terminal marks it failed without running it, so
the executor skips it and everything downstream, and the resume finishes
nothing. `--retry-failed` runs those operations again instead. It re-executes
whatever side effects their first attempt already had, which is why it is an
opt-in. Reactive children recorded under a re-running operation are dropped, so
the new attempt derives its own rather than inheriting the superseded run's.

A resume also checks the artifact directories that later operations read. When
an operation completes, the checkpoint records a digest of its artifact
directory: every file's name, size and content, and every link's target. The
response file the run writes there gets a digest of its own. Before any worker
starts, a resume compares each completed operation's directory with what the
checkpoint recorded and refuses, naming the operation and the directory, when a
file there was changed, added or removed, when the response file was changed or
removed, or when a response file is there that the run did not record writing.
An operation recorded before checkpoints carried digests is not checked, and the
resume says once which operations those are.

The digest stops accidental edits and a worker that only touches artifact
directories. It is not a boundary against a worker that rewrites the checkpoint:
a worker that can write the artifact directories can usually write
`checkpoint.json` too, since by default both live in the run's own directory.

## Diagnose a stuck or failed run

1. Run `li o ctl status ID` to read the recorded lifecycle and reason.
2. Inspect the `flow.log` path printed by a background launch.
3. Open `run.json` to locate the exact state and artifact roots.
4. Run `li doctor` to check imports, core dependencies, Studio reachability,
   and `~/.lionagi` writability.
5. Resume from `checkpoint.json` only after the original process is no longer
   active.

Expected durable evidence is a state-database row plus a run directory. A flow
adds a checkpoint; `--save` adds reviewable output at the chosen path.

Next, use [Studio](studio-getting-started.md) for a visual operating surface,
or [schedules](studio-schedules.md) to trigger durable work automatically.
