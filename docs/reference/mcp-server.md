# MCP Server Reference

The operations LionAGI exposes to an [MCP](https://modelcontextprotocol.io)
client, and the one tool they are reached through.

## Purpose and transport

`li mcp` (equivalently `python -m lionhub.serve.mcp`) starts an MCP server that speaks
over **stdio**. There is no HTTP listener and no port to configure: the client
launches the process and talks to it on its standard streams.

The server is a control plane over the `li` CLI, not a second implementation of
it. Spawn and job verbs run `li` as a detached subprocess and keep a job record
beside it; the remaining verbs run `li <path> --machine` and return the versioned
envelope that command emits. A verb exists here only because it was registered,
so adding a command to the CLI does not widen this surface.

It advertises **one tool**, `request`. Every operation is a namespaced verb
passed to that tool rather than a tool of its own, because an advertised tool
schema is sent to the model on every request in every session for as long as the
server is registered. A verb's parameters are fetched by asking for them.

### Job authority

The stdio server uses the LionAGI home set at startup by `LIONAGI_HOME`. The default is
`~/.lionagi`. A relative home is interpreted from the server's startup directory, and detached
jobs use that same home even when they execute in another directory. Clients and operators
whose servers use the same home share access to jobs in that store, including older detached
jobs whose records lack caller information. This access covers both the inline reply and its
artifact path when polling a job, including after automatic resume. To isolate callers, launch
their servers with separate homes and separate filesystem access to those homes.

## Install and client registration

Use Python 3.11 or later and install the optional `mcp` extra.

```bash
pip install "lionagi[mcp]"
```

You can import `lionhub.serve.mcp` without the extra. `li doctor` checks whether
`fastmcp` is available. If the server import reports `fastmcp`, `mcp`, or
`starlette` missing, `li mcp` exits with status `78` and gives the install
command. Other import failures report the startup error and exit with status `1`.

Register it with any MCP client, for example in an `.mcp.json`:

```json
{
  "mcpServers": {
    "lion": { "command": "li", "args": ["mcp"] }
  }
}
```

The key in `mcpServers` is your client's local name for the entry, and it is
what your client addresses the server by. The name the server reports over the
protocol is `lion`. Earlier builds reported `lionagi`, which is the name older
registrations and logs show.

## The `request` tool

`request` takes two optional inputs:

| Input | Type | Meaning |
|-------|------|---------|
| `ops` | list of objects | Operations to run, each `{"op": "<verb>", "args": {...}}`. A spawn verb's op also carries `"schema_fingerprint"`. At most 8 ops per call. |
| `help` | `true`, a verb name, or `{"verb": ..., "playbook": ...}` | Ask what exists instead of running anything. |

Passing neither is an error that says so. Exceeding the op limit is an error
naming the count, never a truncation that would run part of a batch.

**Result contract.** Ops run **in order**, and a failing op does not stop the
ops beside it. The reply is:

```json
{
  "status": "success",
  "ops": [
    {"ok": true, "op": "job.status", "result": {"...": "..."}}
  ]
}
```

`status` is `"success"` when every op succeeded and `"partial"` when any op did
not. A per-op failure never fails the call, so **the caller must check each
`ok`**. A failed entry carries `error` instead of `result`, with a `kind` and a
`message`, and a rejected op also carries the schema it was judged against, so a
wrong parameter tells you the right shape in the same reply.

Argument validation is closed: an unknown or misspelled parameter is refused by
name rather than ignored. Every value comes back as raw machine JSON, with no
relative timestamps, formatted durations, or tables.

### Asking what exists

`help=true` returns the catalog. Trimmed to its envelope, the reply looks like:

```json
{
  "verbs": [
    {
      "verb": "agent.submit",
      "summary": "Run one agent on one task as a detached background run.",
      "required_unenforced": ["query"],
      "schema_fingerprint": "ae06438e99123763"
    },
    {
      "verb": "schedule.run",
      "available": false,
      "summary": "One schedule run.",
      "cli_path": "schedule run"
    }
  ],
  "verb_count": 75,
  "available_count": 49,
  "max_ops": 8,
  "help_usage": "help=true returns this catalog; help='<verb>' returns that verb's full parameter schema; ..."
}
```

An entry states only what it cannot be read without. `available` and `required`
are omitted at their defaults, so a verb with neither key is available and takes
no required parameters. A verb that is not served here says so and names the
`cli_path` that does run it, rather than repeating why; `help='<verb>'` returns
that reason. The one entry that carries a reason inline is a verb whose schema
failed to build, which reports a defect in this server rather than a deliberate
exclusion.

`help='<verb>'` returns that one verb's full parameter schema:

```json
{
  "verb": "job.status",
  "schema": {
    "type": "object",
    "properties": {
      "run_id": {
        "type": "string",
        "description": "Id of a background run as returned by a submit verb (format YYYYMMDDTHHMMSS-<6hex>). An id with no job record answers with known=false rather than failing."
      }
    },
    "additionalProperties": false,
    "required": ["run_id"],
    "title": "job.status",
    "description": "Current state of a background run: liveness, job record, CLI manifest."
  }
}
```

A spawn verb's help also returns a `schema_fingerprint`, which that verb's ops
must carry beside `args`. A `stale_schema` refusal includes the current value at
`error.detail.schema_fingerprint` and the schema it checked at `error.schema`.
When an earlier op's error in the same response already carries that schema,
whatever the error kind, the refusal carries `error.schema_ref` instead: the
`op_index` of the op holding the copy and that schema's fingerprint. If the
arguments match that schema, retry the op once with the returned fingerprint.
Spawn-verb help states the same rule in `help_usage`. When the verb's
fingerprint depends on an argument help was not given (`play.submit` without a
playbook), `help_usage` says to pass it first.
`help={"verb": "<verb>", "playbook": "<name>", "cwd": "<dir>"}` resolves that
playbook's own declared arguments into the schema. A named playbook is found the
way the submitted run finds it: under the op's `cwd` (project `.lionagi/playbooks/`
from the git root and that directory upward, then `~/.lionagi/playbooks/`), and
under this server's own directory only when no `cwd` is given. Pass the same
`cwd` to help that the op will carry, or the fingerprint may name a different
file.

## The catalog

53 verbs are reachable. Both tables in this section are checked against the
registry by the test suite, so a verb added or withdrawn without updating them
fails a test rather than going unnoticed. The registry is the authority; ask it
directly with:

```bash
python -c "from lionhub.serve.mcp import verbs as v; print(len(v.VERBS)); [print(n) for n in sorted(v.VERBS)]"
```

<!-- mcp-catalog:available:start -->

| Verb | Summary |
|------|---------|
| `account.list` | The subscription accounts this machine declares, with their caps, held slots, running and recent jobs, and the last usage limit recorded. |
| `agent.submit` | Run one agent on one task as a detached background run. |
| `dispatch.ack` | Acknowledge a delivered dispatch with its ack token, so the queue stops redelivering it. A wrong token is refused without echoing the real one. |
| `dispatch.ls` | Rows in the durable dispatch outbox, newest first, without their payloads. |
| `dispatch.purge` | Delete one dispatch row by id, whatever its status, recording an audit row. Deleting by --status/--before is refused here: a sweep deletes rows the caller never named and reports a count for rows that can no longer be inspected. |
| `dispatch.retry` | Return a failed or dead-lettered dispatch to pending so delivery is attempted again. |
| `dispatch.show` | One dispatch row in full, including its payload and ack token. |
| `doctor` | Environment checks and which of them failed. |
| `fanout.submit` | Run N agents on one task in parallel, optionally synthesized. |
| `flow.submit` | Plan and run a DAG of agents with dependencies, in the background. |
| `handshake` | The machine-result contract version this build speaks. |
| `invoke.list` | Recent skill-level invocations, newest first. |
| `job.kill` | Stop a background job by signalling the process group this server created. |
| `job.list` | Recent background jobs, newest first, optionally filtered by status. |
| `job.output` | Console tail, artifact list, and any captured final agent reply. |
| `job.status` | Current state of a background run: liveness, job record, CLI manifest. |
| `job.wait` | Observe runs until terminal or the window closes; partial results, never a bool. |
| `lifecycle` | What the lifecycle store records about one run: whether every session it opened has ended, and with what outcome. |
| `monitor` | Entities in flight right now: sessions, invocations, shows, plays. |
| `play.submit` | Run a saved playbook: a flow whose plan and prompt are already written down. |
| `plugin.info` | One plugin's version, trust state, and everything its manifest declares. |
| `profile.list` | Agent profiles agent.submit would accept here, each with the file it comes from and the configuration it resolves to. |
| `profile.show` | What one agent profile name resolves to: its winning file, the files it shadows, and its effective configuration. |
| `runs` | Recorded runs on disk and what each one wrote. |
| `schedule.apply` | Reconcile a whole ScheduleSet file into the store, atomically: the per-row plan with each row's schedule id, written unless dry_run is set. |
| `schedule.create` | Write a schedule row, and report when its trigger next resolves in the scheduler's own timezone. |
| `schedule.delete` | Remove a schedule row. Reports the deletion the store confirmed. |
| `schedule.disable` | Stop a schedule firing. Reports the state that was committed. |
| `schedule.enable` | Let a schedule fire again. Reports the state that was committed. |
| `schedule.export` | Convert schedule rows into ScheduleSet documents, returned inline. |
| `schedule.get` | One schedule in full, including its ten most recent runs. |
| `schedule.limits` | The global concurrent-fire cap and how many fires are in flight now. |
| `schedule.list` | One page of schedules, newest first, with the matching total and whether rows were omitted. |
| `schedule.runs` | Runs of one schedule, newest first, optionally filtered by status. |
| `schedule.status` | Did it work: the schedule header, its latest run, and that run's verdict. |
| `schedule.trigger` | Fire a schedule now: reports the run id allocated, never that the run ran. |
| `schedule.validate` | Whether a ScheduleSet file resolves, and what each schedule resolves to. |
| `server.info` | Which build is serving: version, contract version, uptime, verb counts. |
| `session.end` | Stop a live named interactive session: SIGTERM to its terminal job, SIGKILL after five seconds, then the end recorded. |
| `session.list` | Named interactive sessions, newest first, each judged live or ended as of this read: the live ones, or every one with all. |
| `session.show` | One named interactive session: its account, conversation id, process and state. |
| `state.ls` | Sessions in the lifecycle store with their branch and message counts. |
| `state.stats` | Store and write-ahead-log size, per-table row counts, session status spread. |
| `state.terminal-consumer.list` | Registered terminal consumers and their outstanding deliveries. |
| `state.version` | The store's recorded schema version beside the one this build writes. |
| `stats.accounts` | Each subscription account's usage windows, as its provider last reported them. |
| `stats.host` | Load average and memory pressure level of the machine this server runs on. |
| `stats.runs` | Run counts and first/last timestamps, grouped by project/kind/agent/model/status. |
| `team.create` | Create a new team with named members. |
| `team.list` | Teams on disk with their members and message counts. |
| `team.receive` | Read inbox messages. |
| `team.send` | Send a message to team members. |
| `team.show` | Show team details and messages. |

<!-- mcp-catalog:available:end -->

For an Antigravity (Gemini CLI) profile, `profile.show` adds `cli_model.name`, the display name
passed to `agy --model`, `cli_model.availability` set to `not_checked`, and
`cli_model.check_command`, the agy arguments the availability check passes for the profile on
this host. Run `li profile show NAME --check-availability` from the same working directory and login
to ask the provider CLI about that account.

There is deliberately **no parameter table here**. A verb's parameters are
projected from the CLI parser at call time, so a table written by hand would
drift away from what the server actually accepts. Ask for the parameters
instead, with `help='<verb>'`, and you get the schema the call will be validated
against rather than a copy of it.

## Operations the surface does not offer

Thirty-two further names are catalogued as **unavailable**, each with its
reason. They are not omissions: a caller that asks what exists gets the name and
why it cannot be called, which is a different answer from the name never having
been considered. The right-hand column below abbreviates the reason; `help=true`
returns each one in full.

<!-- mcp-catalog:unavailable:start -->

| Verb | Summary | Not offered because |
|------|---------|---------------------|
| `casts` | The built-in roles and modes an agent can be composed from. | no machine result |
| `orchestrate.ctl.status` | What a running flow's control plane reports about it. | no machine result |
| `state.doctor` | Read-only inspection of the lifecycle store. | no machine result |
| `state.report-old-names` | Stored message class names lionagi 2.0.0 no longer loads. | no machine result |
| `lionagi-dir.list` | The project .lionagi directories trusted for runs this server starts. | no machine result |
| `state.checkpoint` | Writes against the lifecycle store. | invalidating write |
| `state.import` | Writes against the lifecycle store. | invalidating write |
| `state.import-teams` | Writes against the lifecycle store. | invalidating write |
| `state.prune` | Writes against the lifecycle store. | invalidating write |
| `state.vacuum` | Writes against the lifecycle store. | invalidating write |
| `state.null-content` | Reclaiming the space held by old message bodies. | irreversible loss |
| `state.runs.list` | Run directories by age, with each one's status and size. | no machine result |
| `state.runs.remove` | Removing one finished run's directory. | irreversible loss |
| `hooks.import` | Importing hook commands from another tool's config. | grants privilege |
| `hooks.run` | Answering a Claude Code or Codex hook event from hooks_external. | stdin is this protocol |
| `plugin.disable` | Plugin bundle enablement. | grants privilege |
| `plugin.enable` | Plugin bundle enablement. | grants privilege |
| `plugin.list` | Installed plugin bundles and their trust state. | grants privilege |
| `orchestrate.ctl.msg` | The running-flow control plane. | effect lands elsewhere |
| `orchestrate.ctl.pause` | The running-flow control plane. | effect lands elsewhere |
| `orchestrate.ctl.resume` | The running-flow control plane. | effect lands elsewhere |
| `orchestrate.ctl.resolve` | Close a control whose consumer claimed it and never reported back. | a human's finding, not a report |
| `invoke.end` | Opening and closing a skill-level orchestration record. | no caller identity |
| `invoke.start` | Opening and closing a skill-level orchestration record. | no caller identity |
| `mirror` | Mirror Claude Code sessions into Studio, live. | a process, not a call |
| `studio.start` | The Studio server. | a process, not a call |
| `session.resume` | Running a named interactive session. | needs the caller's terminal |
| `session.start` | Running a named interactive session. | needs the caller's terminal |
| `engine.run` | Run a domain-specific multi-agent pipeline. | spawns without a job record |
| `kill` | Terminate a run, session, play or show by id. | no identity to correlate |
| `mcp` | Serve this surface over stdio. | it is this server |
| `schedule.run` | One schedule run. | already covered |

<!-- mcp-catalog:unavailable:end -->

The largest group is *no machine result*: the CLI path emits no versioned
machine result (`li <path> --machine`), so there is nothing to return that is
not scraped console text. Scraping would make a command's console wording an API
contract, so the fix belongs in the CLI, where the command gains a machine-result
seam. The others are refusals on their own terms rather than gaps waiting to be
filled — a write whose effect no machine result can describe, a path that would
grant the calling agent a right it did not have, a control-plane signal whose
effect lands on a running flow rather than in a reply, a long-lived process
that never returns at all, or a harness's hook command that reads its event
from stdin, which under this server carries the protocol itself.

Asking for one of these inside `ops` returns a catalogued answer rather than a
bare unknown-verb error: the op comes back `ok=false` with an `unavailable`
error carrying that verb's reason and summary. A name that was never registered
at all is a `not_found` error instead, pointing you at `help=true`.

Separately, a small set of CLI paths that grant privilege to the caller has no
verb at all, and no verb accepts opaque argv, so there is no route to them
through this surface.

## Worked example

Submit an agent, then observe it. First ask for the schema, because a spawn
verb's op must carry the fingerprint that help returns. The fingerprint below is
illustrative: it tracks the verb's current schema, so always send the one your
own help call returned rather than a value copied from here.

```json
{"help": "agent.submit"}
```

```json
{
  "verb": "agent.submit",
  "schema": {"type": "object", "properties": {"prompt": {"...": "..."}}, "...": "..."},
  "schema_fingerprint": "947259f8208faddc"
}
```

Then submit:

```json
{
  "ops": [
    {
      "op": "agent.submit",
      "args": {"prompt": "Summarise the changes on this branch.", "agent": "reviewer"},
      "schema_fingerprint": "947259f8208faddc"
    }
  ]
}
```

The reply carries the allocated `run_id`. Poll it, or read what it wrote:

```json
{"ops": [{"op": "job.status", "args": {"run_id": "<run_id>"}}]}
```

```json
{"ops": [{"op": "job.output", "args": {"run_id": "<run_id>"}}]}
```

For a new `agent.submit`, a profile's `read_roots` applies even when the list is empty.
Submission refuses a known unsupported route before recording a job. This includes Codex,
Antigravity, Pi and bundled API providers without `api_tools: write`. An explicit model takes
precedence over the profile's model. Claude Code and API write tools still need their launch
checks. A resumed or continued branch uses its recorded model, so that decision also waits
until launch. Launch checks the actual route in every case, including providers whose
capabilities could not be determined at submission.

An `agent.submit` handle has a nullable `resume_id`. A fresh submit returns
immediately with `resume_id: null`. Agent `job.status` and terminal notices
report the branch ID when the job has an owned, readable snapshot with the
matching branch ID. The snapshot limit is 16 MiB and the metadata limit is
1,024 keys. Unavailable or invalid snapshots produce `resume_id: null`.
A branch that moved from the Anthropic API to the subscription route also
reports null. Submitting that run's ID returns `invalid_input` and asks
the caller to start a new branch before any job is prepared. To
continue the branch, pass the full `run_id` as `agent.submit`'s `resume`
value. The agent loads that run's own saved snapshot, and the submit handle
reports the resolved branch ID. Branch IDs and branch prefixes also work and
use the usual branch lookup. Run IDs must be complete.

For a finished `agent.submit` job, `job.output` looks only at the last new
assistant reply from the leg that ended the job. It skips copies made when
folding context. If the reply contains any non-whitespace text, `final`
preserves the whole text, including leading and trailing whitespace.
`final_path` points to the UTF-8 file in the server's configured runs directory.
An automatic resume keeps the result under the original submitted run ID.

An empty or whitespace-only answer is preserved when the producer records
that the reply supplied text and carried no tool call. An empty string gives
`final: ""` and a zero-byte file. Whitespace is saved verbatim.

A completed job can have no final answer. If the leg adds no reply, or its
last reply is tool-only or has blank text without that evidence, both fields
are null and there is no answer file. This includes blank replies from older
records. An earlier reply never fills the gap. For a tool-only reply, the
terminal notice can still write an empty `notify-final-response.txt`.

If the answer file exceeds 1 MiB, `final` is null and `final_path` still points
to the full reply. Both fields are null while the job is live or when the file
is unavailable. The `tail_chars` argument only affects the console tail.

For an `agent.submit` job, `transcript_path` names the run's saved branch, the
JSON file that holds every message, including each tool call and its arguments.
It is the branch the run's own `run.json` names, and it is reported whether or not
the job has ended. It is null for other job kinds, before the branch is saved, and
when the file is unavailable or is a link.

To block instead of polling, use `job.wait`, which observes runs until they are
terminal or the window closes and returns partial results rather than a bare
boolean. Set the wait window in seconds with `max_wait`. A request that passes
`timeout` is refused with guidance to use `max_wait`.

Because ops run in order in one call, a status read and an output read
can travel together:

```json
{
  "ops": [
    {"op": "job.status", "args": {"run_id": "<run_id>"}},
    {"op": "job.output", "args": {"run_id": "<run_id>"}}
  ]
}
```

Check each entry's `ok`: the second can fail while the first succeeds, and
`status` would then be `"partial"`.

## Terminal state of a background run

`job.status`, `job.list` and `job.wait` all resolve through one classification
path, so no two of them can disagree about the same run. Branch on `terminal`
and `outcome`; `status` is an open producer vocabulary and is for display.

`outcome` is the closed set `succeeded | failed | cancelled | indeterminate`.
**`indeterminate`** paired with `reason_code: "process_gone_without_outcome"` is
how a run ends when an observation positively established that its process is gone — the recorded
pid held no process, it disappeared between two probes, or a live process holds
the number and started at a different time — and no authoritative outcome was
ever reported for it. Nothing survived to write one, so the run is ended here
rather than left waiting forever. When the run recorded that its store refused
the terminal status it decided, `reason_detail` carries `terminal_write_lost` and
`terminal_evidence.decided_status` names that status; when it recorded that its
persistence was turned off, `persistence_degraded`; when its signal persistence
stopped waiting on a store that refused writes, `signal_persistence_degraded`. The
reason code itself keeps the value above.

That end is not a failure. The work may have had its intended effect before the
process died. Consumers must not map it to `failed`, to success, or to
cancellation, and must not retry it automatically: an unreported external side
effect may already have committed.

Fields that describe such an end:

| Field | Meaning |
|-------|---------|
| `reason_code` | why the run ended, when known. `process_gone_without_outcome` covers a conclusive loss with no recorded status; `process_gone_notice_recorded_undelivered` is the narrower case where the run recorded that its terminal notice was never delivered. |
| `reason_detail` | finer cause beside an orphan-reaper reason code: `terminal_write_lost`, `persistence_degraded`, `signal_persistence_degraded` or null. Carried by `job.status`, `job.list` and `job.wait`. |
| `terminal_source` | what wrote the end: `cli_terminal_hook`, `lifecycle_cache`, `spawn_failure`, `mcp_kill`, or `mcp_orphan_reaper`. Null on records written before the field existed. Carried by both `job.status` and `job.list`. |
| `terminal_evidence` | bounded evidence behind an inferred end: its kind and classification, and (for `pid_recycled` after two agreeing live reads) the create-time reads compared, the tolerance, who observed it, and the foreign run id read from the marker inherited by the process at that pid. Never argv, environment, logs or payloads. |
| `liveness_conclusion` | what the observation established: `process_gone`, `alive` or `unknown`. Only `process_gone` can end a run. |
| `late_report` | null unless a run's actual owner (the CLI hook or the lifecycle store) reported an end *after* an orphan reap had already recorded one. Terminal state is first-writer-wins — the reap's `indeterminate` is never replaced — so a late report is recorded here instead, bounded to `{source: "hook"\|"lifecycle", status, outcome, reason_code, reported_at}`; a second late report is dropped rather than overwriting the first. |
| `reap_contradicted_by_fresh_probe` / `reap_contradicted_by_owner_report` | true when a reaper-ended record's own latest liveness probe, or a `late_report`, disagrees with the reap's conclusion. Neither ever moves the recorded end; both only name a contradiction a reader would otherwise have to notice by diffing fields itself. |

An `unknown` conclusion — a pid the OS cannot be asked about, an identity probe
that was denied or unreadable — never ends a run. Those stay non-terminal and
advisory (`possibly_orphaned`), and `job.wait` reports them under
`stopped_without_end`.

**`finished_at` on a run ended this way is when the end was established and recorded,
not when the process exited**, which nothing surviving can report. Any duration
derived from it is an upper bound on how long the run actually ran.

`job.wait`'s **`all_terminal` means every valid requested run has a recorded
end**, including `indeterminate` ones. It does not mean every run succeeded or reported
an outcome — read each entry's `outcome` for that.

## Subscription accounts (`account.list`)

`account.list` takes no arguments. It returns one row per account that
`accounts.toml` and the `claude-<name>` token files declare (see
[subscription accounts](../internals/subscription-accounts.md)), plus the time it
read them:

| Field | Derived from |
|-------|--------------|
| `name`, `provider`, `source`, `max_concurrent` | the account's row: `source` is `file`, `keychain`, `dotenv` or `home`; `max_concurrent` is null when the row sets no cap |
| `slots_held`, `enforced_cap` | the account's machine-wide admission pool, which counts every CLI agent on the account however it was started; `enforced_cap` is the smallest cap a current holder recorded, null when none holds a slot; both null when the pool cannot be read |
| `running` | this server's agent jobs not yet terminal |
| `completed_24h` | this server's agent jobs that reached a terminal state with `finished_at` inside `window_hours` of `read_at` |
| `last_limit`, `last_limit_reason` | for a codex account, the newest of its jobs whose run ended in `ProviderQuotaError`: `run_id`, `at` (when the job ended) and `reset_text`, the reset time in the provider's own words, which carry no time zone; otherwise null with `none_in_job_records`. Claude Code limits are `not_recorded`: no refusal of that provider has been captured to classify |

A job counts for the account its run resolved (its `run.json`) or, before the run
has written one, for the account its submission asked for. A running job that asked
for an account by name before its provider is known counts in
`unattributed_running`. Job records written before jobs carried an account count for
no account, and nothing is backfilled; the reply's `history` field says so. Names
that are declared and do not resolve (defined twice, a malformed row, a Codex home
that is gone) are listed under `unresolved` with their provider.

The reply never carries a token, a token file path, a keychain item, a `.env` file
or a Codex home. An accounts directory setting or `accounts.toml` that cannot be
read fails the call as `unavailable`.

## Compatibility

An earlier version of this server advertised one tool per operation, with flat
names such as `submit_agent`, `job_status` and `server_info`. Those names were
accepted inside `ops` for one release. The server now refuses them as `not_found`.
Use the following namespaced verbs when migrating a script.

| Removed name | Namespaced verb |
| --- | --- |
| `submit_agent` | `agent.submit` |
| `submit_flow` | `flow.submit` |
| `submit_fanout` | `fanout.submit` |
| `submit_play` | `play.submit` |
| `job_status` | `job.status` |
| `job_output` | `job.output` |
| `job_kill` | `job.kill` |
| `job_wait` | `job.wait` |
| `jobs_list` | `job.list` |
| `server_info` | `server.info` |

If your client shows a single entry in `tools/list`, that is correct and
current. The operations are behind `request`, and `help=true` lists them.
