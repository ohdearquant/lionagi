# Scheduling Workflows

Run agents, commands, playbooks, and flows on a schedule — no chat session, no
babysitting. This guide is the shortest path from nothing to a working scheduled
workflow, using only commands that exist today.

## Prerequisites

Start the Studio daemon once (it hosts the scheduler engine):

```bash
li studio start          # backend on 127.0.0.1:8765
curl -s 127.0.0.1:8765/api/admin/health   # verify it is up
```

`li studio start` runs the server in the **foreground** — it does not daemonize.
Run it under your init system (launchd/systemd) or detach it yourself
(`setsid`/`start_new_session`) for anything long-lived; a terminal or task
runner that later reaps its children takes every schedule down with it.

## One-off schedules: typed quick-create

The fastest way to schedule a single thing. Each action kind is a subcommand with
only the flags that kind actually needs:

```bash
# An agent run every morning at 06:00 New York time
li schedule create agent nightly-review \
  --profile reviewer --prompt-file review-prompt.txt \
  --cron "0 6 * * *" --timezone America/New_York

# A command every 15 minutes (the executable goes after a trailing --).
# Command actions are security-gated: the executable name must appear in
# LIONAGI_SCHEDULER_COMMAND_ALLOWLIST (comma-separated), must be a bare
# PATH-resolvable name (no path separators), and arguments must be positional
# — tokens starting with '-' are rejected. Two environments read that variable,
# not one: the daemon's gates the spawn, and YOUR shell's gates the command
# below, because every path that accepts a command target re-checks it in its
# own process. Unset in your shell, it allows nothing and this refuses.
LIONAGI_SCHEDULER_COMMAND_ALLOWLIST=refresh-index li schedule create command refresh-index --every 15m -- refresh-index nightly

# A flow document fired once at an absolute instant
li schedule create flow release-pipeline \
  --file pipelines/release.flow.yaml \
  --at 2026-08-01T09:00:00-04:00

# A playbook fired when PRs change on a repository
li schedule create playbook pr-triage \
  --playbook triage --github myorg/myrepo --github-filter '{"state": "open"}'
```

Notes that save debugging time:

- `--cron` requires `--timezone` (an IANA name). Expressions resolve in that
  timezone, DST-aware. There is no silent UTC surprise.
- `--at` demands a full RFC 3339 instant with a UTC offset; it implies max-runs 1.
- The working directory is captured at creation time (`--cwd`, defaulting to where
  you ran the command) and persists with the schedule. Where the daemon was started
  no longer matters for new schedules.
- Guardrails are flags, not afterthoughts: `--max-runs`, `--budget-usd`,
  `--budget-tokens`, `--overlap skip|allow`, `--missed-fire skip|run_once`.

## Recurring automation as one file: ScheduleSet

For anything beyond a couple of ad-hoc entries, declare all schedules in one YAML
document and reconcile it. The file is the source of truth; applying it creates,
updates, and (for rows the file owns) disables schedules atomically.

```yaml
apiVersion: lionagi.io/v1alpha1
kind: ScheduleSet
metadata:
  name: automation
  project: demo
schedules:
  nightly-review:
    trigger:
      cron:
        expression: "0 6 * * *"
        timezone: America/New_York
    target:
      kind: agent
      profile: reviewer
      prompt: "Review yesterday's changes and write a summary."
    policies:
      overlap: skip
      budget:
        usd: 2.0
  refresh-index:
    trigger:
      every: 15m
    target:
      kind: command
      executable: refresh-index   # must be in LIONAGI_SCHEDULER_COMMAND_ALLOWLIST
      args: ["nightly"]           # positional tokens only; '-' prefixes rejected
      passEnv: [GH_TOKEN]         # the credentials this command needs, by name
    notify:
      "on": [failed]
      command: "notify-send 'refresh-index failed'"
```

Validate without touching the database, preview the reconciliation, then apply:

```bash
LIONAGI_SCHEDULER_COMMAND_ALLOWLIST=refresh-index li schedule validate schedules.yaml
LIONAGI_SCHEDULER_COMMAND_ALLOWLIST=refresh-index li schedule apply schedules.yaml --dry-run
LIONAGI_SCHEDULER_COMMAND_ALLOWLIST=refresh-index li schedule apply schedules.yaml
```

The prefix is needed because each of these validates the command allow-list in its
OWN environment, so a set with a command target needs the variable here and not
only in the daemon. A set with no command target does not need it at all.

Notes:

- Quote the notify `"on"` key. Unquoted `on:` is YAML 1.1 boolean `true` and the
  parser will reject the document with a pointed error.
- `notify.on` takes terminal statuses (`completed`, `failed`, ...); the command
  runs once per matching terminal event, and a notify failure never affects the
  run's own outcome.
- Target kinds: `agent`, `command`, `playbook`, `flow`. A schedule this set created
  that later disappears from the file is disabled on the next apply (not deleted —
  its run history stays queryable).
- `passEnv` lists the credential variables a command target needs. Names only: the
  value stays in the daemon's environment. See
  [Credentials a command receives](#credentials-a-command-receives).
- In a project-scoped document a member whose `execution` omits `project`, or
  sets it to an empty string (`project: ""`), runs under the document's
  `metadata.project`; in a global document it has no project unless it names one.
  A project written as YAML null, whether `project: null`, `project: ~` or
  `project:` with nothing after it, means the schedule has no project: YAML reads
  those three alike, so quote a project actually named `null` (`project: "null"`)
  to name that project rather than declare none. A quoted name is used verbatim,
  but it still has to be a runnable identifier to spawn -- `project: "~"` or
  `project: "  "` name projects that fail at fire time. `li schedule export`
  writes every member's stored project explicitly, `null` included, so re-applying
  an export reproduces it. The difference matters: a declaration always gives its
  member a working directory of its own, so the project is a fallback directory
  used only when that one is unusable, and it is passed as `--project` to the
  `agent` and `flow_yaml` commands a declaration spawns.
- `li schedule export --check-live` reports each declared schedule whose stored
  settings no longer match its declaration as `DRIFTED`, naming the settings and
  not their values, and exits 2. A schedule disabled by hand is reported too.
  `apply` does not repair such a schedule while the file is unchanged: it plans
  `UNCHANGED`.

## Credentials a command receives

A scheduled command starts with the daemon's environment, and that can hold API keys and
tokens the command has no use for. List the ones it needs by name:

- in a document, `passEnv: [GH_TOKEN]` on the command target;
- with `li schedule create`, `--action-pass-env GH_TOKEN`, once per name;
- over HTTP, `action_pass_env` on a schedule, a launch, or a queued task's `args`;
- in a chained action, `pass_env`. It never takes over the list of the schedule it follows.

In this release a command still receives every variable it received before, listed or not. When
the daemon's environment holds a credential the action does not list, the run says so:

```text
  credentials not listed in passEnv: GH_TOKEN, OPENAI_API_KEY
```

`li schedule runs` prints that line and `li status` prints the same names, and the daemon's log
names the schedule once and again when the set changes. The names are written before the command
starts, so a run that failed earlier has them too. **A later release removes the unlisted ones
before the command starts**, so add each name a command needs and leave the rest. A command that
needs none can stay as it is.

`li schedule apply --dry-run` prints the names a change adds or removes, such as
`passEnv +GH_TOKEN`, before anything is written. The state store's address and the Studio token
are never given to a command, and listing one is refused.

## Event-driven recipe: review every PR change

A github trigger polls a repository and fires once per pull request that changed
since the last poll — new PRs and new pushes to open PRs both count. The event's
fields are available to the agent prompt as `{{var}}` templates: `pr_number`,
`pr_title`, `pr_url`, `pr_author`, `head_sha`, `draft`, `is_same_repo`.

```bash
li schedule create agent pr-review \
  --profile reviewer \
  --prompt 'Review PR #{{pr_number}} ("{{pr_title}}") at {{pr_url}}, head {{head_sha}}.
Read the full diff, then post one review comment: verdict, the head SHA you
reviewed, and any findings with file:line anchors.' \
  --github myorg/myrepo \
  --github-filter '{"draft": false, "same_repo_only": true, "once_per_head": true}'
```

Two filter notes that are really safety notes:

- `"same_repo_only": true` excludes PRs from forks. Fork PRs carry untrusted content —
  code, PR bodies, and comments can all embed instructions aimed at your reviewing
  agent — so keep automated agents off them and route fork PRs to a human instead.
- `"draft": false` skips drafts, so authors can push work-in-progress without
  burning review runs.

`"once_per_head": true` fires once per head commit instead of once per change.
Without it, anything that moves a PR's `updated_at` (a comment, a label, a title
edit, an approval) lists the PR again and runs the action a second time on
a commit it already read. With it, only a head the schedule has not run on fires,
so a force-push back to an earlier head does not fire again either. A run that
started and then failed still counts, and its head is not retried: watch the
schedule's failed runs. A run refused before its process started does not count,
and its head is offered again on the PR's next change. The match reads the
schedule's run history, which retention prunes: terminal runs older than
`LIONAGI_STUDIO_PRUNE_KEEP_DAYS` (30 days by default) are deleted, and a head
whose runs were all pruned can fire again. The key is refused together with
`"event": "pr_merged"`, which already fires once per merge.

`"result_dir": "/absolute/path"` keeps each run's outcome as a file the next step can
read without parsing logs. Once a run ends, the scheduler writes
`<result_dir>/<owner>/<repo>/pr-<number>/<head_sha>.md`: a header between `---` lines
naming `repo`, `pr`, `head`, `run_id`, `status`, `ended_at` and `truncated`, then, when the
run completed, the action's standard output. The body keeps the last 1 MiB, and
`truncated: true` says it is that tail and not the whole output. A run that started and then
failed, timed out or was cancelled gets the header alone. A run refused before its process
started writes nothing, the same line `once_per_head` draws, and its head is offered again.
The action is never handed the path: the scheduler is the file's only writer, and when
something else ended the run first (a cancel from the command line, for one) it writes no
file. A chained follow-up writes none either. The file is replaced atomically, a temporary
file in the same directory renamed over the old one, so a reader sees the previous file whole
or the new one whole; a crash between the two can leave a `.<head_sha>.md.<random>.tmp` file
beside it. The key requires `"once_per_head": true` and an absolute path, and the repository,
pull request number and head are checked against GitHub's name characters and a lowercase
hex commit id before any path is built. A file that cannot be written is logged and leaves
the run's outcome as it was.

Read only the first block between `---` lines as the outcome. The body is the action's own
output and can hold any text, lines that look like a header included. The file is created
readable and writable by its owner alone (mode 0600), so a reader runs as the scheduler's
user. Files are kept until you remove them: the scheduler never deletes anything under
`result_dir`, and an existing symlink under it is followed.

`"notify": "<target>"` (requires `result_dir`) tells someone the file is there. The target
may not start with `-`. Once the file is written and the run is recorded, the scheduler runs
the delivery command terminal notices use: the schedule's
`notify_command`, else the `notify.on_terminal` setting read for the schedule's directory.
The command runs by argv, never through a shell, with `{target}`, `{run_id}` and `{status}`
replaced in its arguments, and reads JSON on standard input carrying `repo`, `pr`, `head`,
`run_id`, `status`, `result_path` and `target`. The run's `notice` field records
`{target, delivered, reason, exit_code}`: `reason` is `notify_target_refused` when the stored
target fails the check made when the schedule is saved, `no_delivery_command` when nothing is
configured, `delivery_command_failed` when the command could not start,
`delivery_command_timed_out` when it ran past its time, `delivery_command_exited_<code>` for a
non-zero exit, `result_file_not_written` when the file could not be written and
`scheduler_shutdown` when the scheduler stopped first; no command is run for a refused target
or at shutdown. A notice that does not go out is logged and never changes
the run's outcome.

`"result_within": "30m"` (requires `notify`) says when a head has waited too long for its
result. The value is a whole number with `s`, `m`, `h` or `d`, at most `30d`. Each poll notes
when it first saw every head the filter admits. Once that much time has passed and the head's
result file is missing or names a status other than `completed`, the scheduler reads the pull
request from GitHub: if it is still open on that head, the delivery command runs with
`{status}` replaced by `result_missing` and `{run_id}` by an empty string, and reads JSON
carrying `repo`, `pr`, `head`, `status`, `case` (`none` when there is no file, `failed` when
the file names another status), `first_seen_at`, `result_within_seconds`, `result_path` and
`target`. A pull request that was closed or merged, or that moved to a new head, is not
alerted about, and a new head starts its own clock. A head found with its completed result is
not checked again. One check asks GitHub about at most 10 pull requests; the rest wait for the
next poll. A pull request GitHub did not answer for is asked again after a minute, then after
twice as long each time it fails again, up to an hour. The alert goes out at most once per head
within the run retention period: once retention removes the record of an alert, a pull
request still open on the same head is noted again and can be alerted about again after a
fresh `result_within`. A head that has not yet fallen due is never removed by retention.

Pinning the reviewed `head_sha` into the review output is what makes automated
reviews trustworthy: a verdict is only meaningful for the exact commit it read,
and the next push fires a fresh run with a fresh SHA.

## One-shots and bounded schedules

Three ways to bound how often a schedule fires, and when each fits:

- `--at <instant>` — a point-in-time trigger. Fires exactly once at that instant
  (it implies max-runs 1). The right tool when you know the wall-clock time.
- `--every ... --once` (sugar for `--max-runs 1`) — "fire once, as soon as the
  scheduler picks it up." The idiom for launching a long job detached from your
  terminal: create it with a short interval and `--once`, and the first tick runs
  it.
- `--max-runs N` — a lifetime cap. The schedule auto-disables once N runs have
  fired; re-enabling it later does not reset the counter.

How the budget is counted, because it matters for long-running actions:

- A run consumes budget when it **fires**, not when it finishes. In-flight
  (`running`) and reaped (`timed_out`) runs count, so a one-shot whose action is
  still executing — or whose action timed out — never fires a second time.
- Overlap `skip` rows do not count: while a long one-shot is still executing, an
  interval trigger keeps ticking and records a `skipped` row per tick (visible in
  `li schedule runs`). That is bookkeeping noise, not extra work — the action ran
  once. If the rows bother you, `--at` a real instant instead of polling with an
  interval.

## Measuring schedules: cost, time, and model fit

Every scheduled spawn records what it used: the spawned session rows in
`~/.lionagi/state.db` carry `model`, `effort`, `input_tokens`, `output_tokens`,
`total_cost_usd`, and start/end timestamps, and each `schedule_runs` row links to
its invocation. That makes a schedule a **measurable recipe**: a pinned
combination of task, prompt, model, and effort whose cost and outcome accumulate
run over run.

Read it back with a read-only query:

```bash
sqlite3 "file:$HOME/.lionagi/state.db?mode=ro" "
  SELECT sc.name,
         COUNT(*)                              AS runs,
         ROUND(SUM(s.total_cost_usd), 2)       AS usd,
         SUM(s.output_tokens)                  AS out_tokens,
         ROUND(AVG(s.ended_at - s.started_at)) AS avg_secs
  FROM schedule_runs r
  JOIN schedules  sc ON sc.id = r.schedule_id
  JOIN sessions   s  ON s.invocation_id = r.invocation_id
  WHERE r.fired_at > strftime('%s','now','-7 days')
  GROUP BY sc.name ORDER BY usd DESC;"
```

What to do with the numbers: for each recurring task, start with the cheapest
model tier you believe could do it, and let the run history argue. If a recipe
succeeds consistently, try the next tier down; if it fails or needs rework,
escalate one tier and re-measure. Model routing decided by accumulated per-recipe
evidence beats a static "always use the big model" rule — most recurring
automation (report generation, triage, polling probes, draft passes) is exactly
where smaller models earn their keep, and the schedule is the natural unit to
prove it per task rather than argue it in general.

## Did it work?

```bash
li schedule list                 # first 100 schedules, newest update first
li schedule list --offset 100    # next 100
li schedule status <id>          # "did it work" summary for one schedule
li schedule runs <id> --limit 10 # recent runs
li schedule run <run-id>         # one run in detail
li schedule trigger <id>         # fire now, without waiting for the trigger
li monitor run <run-id>          # block until a run reaches a terminal state
```

Use `--limit` to choose a page size from 1 to 200 and `--offset` to skip rows,
starting at zero. Both `li schedule list` and `li --machine schedule list`
use the same order. Schedules with equal update times sort by ID. If schedules
change while you page through them, start over to get the new ordering.

`GET /api/schedules/` accepts the same `limit` and `offset` query parameters.
The default is 100 rows at offset 0. The `enabled`, `trigger_type` and `project`
filters apply before counting. The API and machine output include `total`
and `truncated`. The latter is true whenever the page omits matching rows,
including rows before the offset. The machine field `count` counts only the
rows returned. Add `count` to the offset to get the next page, stopping when
the sum reaches `total`. With an older daemon both new fields are null and a
request for a different page is refused.

For runs nobody watches live, make artifact presence part of your triage: a
`completed` status with a missing artifact is the classic silent failure of any
recurring system.

The daemon's own stderr says when it fires. However the app is served
(`li studio`, `python -m lionagi.studio`, or `uvicorn lionagi.studio.app:app` as
in the container image), the scheduler's INFO records print one line each, with
a UTC timestamp:

```text
2026-10-18T21:26:40.512Z INFO:lionagi.studio.scheduler.engine:Firing schedule nightly-review (run 065ae8d3, chain_depth=0)
```

A due evaluation can end without that line. The concurrent-fire cap and a
rolling `rate_limit` each log one line when they start holding a schedule back,
not one per tick; the cap also records skipped runs, the rate limit records
none. An `overlap_policy="skip"` schedule whose previous run is still going
records a skipped run and prints nothing at INFO. A threshold that is not
breached and a GitHub poll that finds no new events print nothing and record no
run; the threshold stamps the schedule's `last_evaluated_at`. Read
`li schedule runs <id>` (below) before reading a quiet log as a stopped
scheduler. Whether the loop itself is advancing is what `li doctor` checks, through
the daemon's readiness route; `/health` answers only whether the process is up.

While the app serves, the scheduler's records go to this stderr line and not to
handlers on the root logger. A handler meant to receive them is added to the
`lionagi.studio.scheduler` logger itself.

## Inspect skipped runs and capacity

`li schedule runs <id>` and `li schedule run <run-id>` show why a run was skipped
when a reason was recorded. Their JSON output includes `reason_code` and
`reason_summary`; `outcome.code` stays `skipped`, while `outcome.summary` uses
the recorded reason. This includes capacity deferrals, overlap, missed fires,
and budget limits.

When the global concurrent-fire cap is full, a due schedule stays due and retries
on the next scheduler tick. Its recorded reason is `schedule.deferred.capacity`.
The daemon logs one INFO line at the start of each deferral episode with the
schedule name and ID, in-flight count, and cap. A skipped run is recorded on
the first deferral, then on the 11th, 21st, and so on. The episode ends at the
schedule's first due evaluation the cap does not defer, whether that evaluation
fires or not; a manual trigger does not end it. The next episode starts with a
new log line and skipped run.

`li schedule limits` and the schedules limits API expose `current_holders`
alongside `current_inflight`. Each holder contains:

- `schedule_id`: the schedule holding the slot.
- `path`: `scheduled`, `missed_fire`, `manual`, or `github_event`. A GitHub poll
  holds no slot while it fetches; each event it dispatches holds its own.
- `acquired_at`: when the slot was acquired, in Unix epoch seconds.

A released slot disappears from the holder list. Within each tick, timed
schedules are evaluated by oldest `next_fire_at` first, so a deferred schedule
is considered before one that became due later. GitHub poll passes start after
those checks because polling has a separate cadence and runs asynchronously.

## Stopping things

```bash
li schedule disable <id> --reason "upstream outage"   # keep the row, stop firing
li schedule delete <id>    # remove it
li kill <run-or-session-id>  # stop an in-flight run, reaping detached workers
```

`li schedule disable` requires `--reason`, and refuses a blank one before it
calls the daemon. When an enabled schedule is disabled, the reason is kept in its
definition history. If the schedule is already disabled, the disable is refused
with an explicit "reason was not recorded" error and adds no history entry.

`li schedule enable` and `li schedule disable` also send who is making the
change: the khive actor named in `.khive/config.toml` of the directory the
command runs from (or `KHIVE_ACTOR` when that names none) and that directory.
The daemon cannot check either, so the history entry records them as
client-reported, and `li schedule status` shows the last change as, for example,
`changed:     disabled by agent:ops (client-reported) — upstream outage`.
The MCP `schedule.enable` and `schedule.disable` verbs send the same claims with
`mcp` as the origin. The origin is client-reported too; the entry's source is
always `http`, the daemon route the change arrived through. An actor or directory that is blank, or that holds a control
or format character, is refused, and `li schedule status` prints any control
character in a stored actor or reason as its escape.

The HTTP routes themselves still accept an enable or disable with no body, as
older clients send it. Such a disable is recorded without a reason, and such a
change is recorded as arriving over HTTP with no actor or directory. Repeating a
disable without a reason through the route remains an idempotent success and adds
no history entry.

### Starting the daemon with every schedule held

Every `li schedule` command talks to the running daemon, so a schedule cannot be
disabled while the daemon is down, and a daemon that starts runs its startup
recovery at once: a `run_once` schedule fires one catch-up run, a launch that was
recorded but never confirmed is fired again, and a GitHub poll fires for the
events it has not seen. To settle the schedules first, start the daemon with
`LIONAGI_SCHEDULER_HOLD=1`. It then serves its API with the scheduler engine not
started, and nothing fires:

```bash
LIONAGI_SCHEDULER_HOLD=1 python -m lionagi_studio   # or: li studio
li schedule list
li schedule disable <id> --reason "held while the daemon was down"
li schedule enable <id>
```

Then restart the daemon without the variable. Only enabled schedules are read at
start: a disabled one stays quiet, and a cron schedule enabled during the hold
has its next fire computed from the time it was enabled. Any other enabled
schedule keeps its stored next fire, and when that time has passed its
missed-fire policy decides at start: `skip` records a skip, `run_once` fires
once. A value other than
`1`, `true`, `yes`, `on`, `0`, `false`, `no`, `off` or empty stops the start
with an error that names the variable.

## When something misbehaves

- `li schedule get <id>` shows the resolved trigger and next fire time — check
  `next_fire_at` first; a one-shot whose instant already passed will not fire.
- Schedule spawns run `li` from the schedule's stored working directory. After
  reinstalling lionagi into the environment a schedule uses, run `li --version`
  there once — an import-broken install fails at spawn, which otherwise surfaces
  only as failed runs.
- `li schedule limits` shows the global concurrent-fire cap and current slot
  holders if runs seem queued; see [skipped runs and capacity](#inspect-skipped-runs-and-capacity).
