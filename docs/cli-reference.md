# CLI Reference

The CLI has two jobs: run agent work and operate the durable lifecycle around it.
Start with `li agent`; move to fan-out or flow only when the work needs more than one
worker.

## Command map

### Run work

| Command | Purpose |
|---------|---------|
| `li agent [MODEL] PROMPT` | Run or resume one worker |
| `li o fanout [MODEL] PROMPT` | Decompose into independent workers, optionally synthesize |
| `li o flow [MODEL] PROMPT` | Plan and execute a dependency-aware, reactive graph |
| `li play NAME [ARGS]` | Run a reusable playbook (`li o flow -p NAME`) |
| `li engine run KIND SPEC` | Run a built-in coding, hypothesis, planning, research, or review engine |

### Observe and control

| Command | Purpose |
|---------|---------|
| `li monitor` / `li mon` | List or watch sessions, invocations, plays, shows, and runs |
| `li wait ID...` | Block until any mix of durable entity IDs reaches a terminal state |
| `li monitor run ID...` | Wait for scheduled runs and their chains; optionally keep watching |
| `li agent status [ID]` | Read stable session/invocation status, optionally as JSON |
| `li o ctl {status,pause,resume,msg}` | Inspect or steer a live flow by ID |
| `li kill ID` | Terminate one running entity or sweep stale processes; play kills cannot reach their workers and exit non-zero saying so; show ids are not directly killable ([details](#li-kill)) |

### Reuse, coordination, and operation

| Command | Purpose |
|---------|---------|
| `li team {create,list,show,send,receive}` | Durable team inboxes across processes |
| `li casts [NAME]` | Inspect built-in roles or modes |
| `li skill {NAME,list,show}` | Read installed static skill instructions |
| `li plugin {list,info,trust,enable,disable}` | Inspect and activate trusted plugin bundles |
| `li hooks {import,trust}` | Import Claude Code / Codex hook configs and trust the imported commands. Over MCP, `agent.submit` carries one leg's hook file instead: `hooks_from`, `hooks_from_format` and `hooks_from_carry` (ADR-0048 Amendment 1) |
| `li lionagi-dir {trust,untrust,list}` | Trust a project's `.lionagi` directory for runs the MCP server starts |
| `li invoke {start,end,list}` | Group sessions under one higher-level invocation |
| `li studio [start]` | Start the Studio backend and selected frontend mode |
| `li schedule {list,get,limits,create,enable,disable,trigger,delete,runs}` | Manage schedules through the Studio API |
| `li remote {run,status,output,cancel}` | Run agent legs on a remote leg host ([guide](guides/remote-legs.md)) |
| `li state {import,import-teams,ls,stats,checkpoint,vacuum,prune,doctor,migrate}` | Inspect and maintain StateDB |
| `li dispatch {ls,show,ack,retry,purge}` | Operate the durable dispatch outbox |
| `li stats runs` | Aggregate run reporting from StateDB |
| `li stats host` | Load average and memory pressure level of this machine, read in process |
| `li stats accounts` | Each subscription account's usage windows, as its provider last reported them ([details](internals/subscription-accounts.md#usage-windows)) |
| `li mirror` | Mirror Claude Code transcripts into StateDB/Studio |
| `li mcp` | Serve an MCP server that submits `li` runs as background jobs ([details](#li-mcp)) |
| `li profile show NAME [--check-availability]` | Inspect the configured agent model and its resolved Antigravity CLI name; with the flag, check a codex or Antigravity model against the account the profile runs on. Add `--machine` for the profile record. |
| `li session {start,resume,end,list,show}` | Run a profile's Claude Code or Codex model interactively in this terminal under a name, on a named account; `list`, `show` and `end` also answer with `--machine` ([ADR-0143](adr/ADR-0143-named-interactive-sessions.md)) |
| `li doctor` | Check installation, dependencies, Studio reachability, writable state, and the codex sandbox probe record ([details](#codex-sandbox-probe-record)) |
| `li doctor --child-env [PROVIDER]` | Name the environment variables an agent would no longer inherit under the `child_env` allow-list, and the launches it would stop ([details](#which-variables-an-agent-inherits)) |
| `li doctor --probe-anthropic-account NAME` | Send one billed request on a named account blocked for low credit or its spend limit and clear its block only on a 2xx response; runs only from an interactive terminal |

For a Gemini CLI profile, ordinary inspection reports `cli_model.name`,
`cli_model.availability` (`not_checked`) and `cli_model.check_command`, the agy arguments
the check would pass for this profile on this host (on macOS the check runs that command
inside the sandbox a run of the profile gets). Add `--check-availability` to run
`agy models` using the workspace and login a run would use. The result is `available` when
the model is listed, `unavailable` when the CLI returns a complete recognized list that
omits it, and `unknown` when the CLI is missing, refuses the probe, times out, or produces
an inconclusive response; `cli_model.reason` says which: the CLI was not found, the listing
did not finish within 10 seconds, printed more than 64 KiB or wrote to its standard error,
the CLI failed (with the first line it gave), or the output is not a complete, recognized
model list. Inspection sends no prompt. The model list and account credentials are absent
from the result.

For a Claude Code profile, `--check-availability` reports `unknown` with the reason `li agent`
gives: the CLI has no command that lists an account's models. For a profile whose model runs
on no CLI account (an API model), it reports `availability` `not_applicable` and a `reason`,
with `name` null, so a check that does not apply never reads as one that failed.

For a codex profile, `--check-availability` makes the check `li agent` makes before a new codex
run that is handed no MCP servers: `codex debug models` in the codex home the profile's
`account` or `codex_home` names, else this process's own, and a model that names a codex config
profile is checked as the model that profile resolves to. A run's MCP servers come from how it
is launched, not from the profile, and a server that carries `env` or `http_headers` makes the
run select a codex profile of its own in place of the home config's root `profile` key, which
can change the answer. `cli_model` then holds that model's `name`, its `availability`
(`available`, `unavailable` or `unknown`) and the check's `reason`. The answer is `unknown` when
the home holds no sign-in, when the CLI does not fetch the account's list during the check, when
the listing fails or prints something of another shape, when the config sends the model to a
model provider other than the sign-in's own, and when a codex config profile cannot be read,
while a run of that model fails before it starts. The listing runs outside any sandbox, as it
does before a run: it fetches the account's model list over the network with that home's sign-in
and rewrites `models_cache.json` in the home. It sends no prompt. Without the flag a codex
profile reports no `cli_model`.

Checks of one codex home, by `li agent` runs and by this command alike, share one listing: one
`codex debug models` runs per home at a time, and its answer, a list or the reason there is none,
serves every check of that home that starts within 60 seconds after it ends. An answer taken from
an earlier check says so in its `reason`, with how many seconds earlier the list was fetched. The
shared answers are kept under `LIONAGI_HOME/model-lists`, one file per codex home, readable by
its owner only; a check whose `model-lists` is a link or open to other users does not share and
lists on its own. Each file holds the home's path and its model names, or the reason there
were none, and nothing of the sign-in. A sign-in changed in a codex home is seen by the
checks that start once the shared answer is 60 seconds old.

### Codex sandbox probe record

While the child sandbox is on, a codex launch runs only on a codex binary whose probe
record shows that it enforces lionagi's permission profile. The `codex_probe_record`
check of `li doctor` reads the record of the codex binary a launch would run, the way a
launch reads it, and probes nothing: the only process it starts is `codex --version`,
which a launch also runs to find the record. It warns when the record is missing, is of a format
this release does not read, or was made for other bytes of the binary: every codex launch
is refused at spawn until `python -m lionhub.providers.openai.codex_sandbox_probe` writes
a new one. For a present record it names each kind of launch the record refuses (a run
with the network off, a heavy run whose codex config sets `network_access` on, a run with
a scratch directory, a read-only run with a scratch directory) with the probe arms that
did not pass, and the kinds it admits, and it names an arm the probe could not measure on
its host (the proxy fetch of a heavy run with the network on, when the probe itself could
not fetch) as unknown. It also lists record files of other formats for
the same binary. With the child sandbox switched off no launch reads the record, so the
check reports it without a warning.

`play`, `skill`, and `wait` are compatibility-friendly top-level conveniences handled
before the normal argparse registry, so they may not appear in the command list printed
by `li --help`. They are supported surfaces and are documented here.

Reusable definitions can be project-local, user-global, or supplied by a trusted
plugin:

| Primitive | Location | Invocation |
|-----------|----------|------------|
| Agent profile | `.lionagi/agents/<name>/<name>.md` | `li agent -a <name>` / `li o flow -a <name>` |
| Skill (static ref) | `~/.lionagi/skills/<name>/SKILL.md` | `li skill <name>` |
| Playbook (parametric flow) | `.lionagi/playbooks/`, `~/.lionagi/playbooks/`, or a trusted plugin | `li play <name>` |
| Plugin bundle | `.lionagi/plugins/<name>/plugin.yaml` | `li plugin info <name>` |

See the [repository examples](https://github.com/ohdearquant/lionagi/tree/main/examples)
for minimal templates of each.

---

## Shared run flags

Available on `li agent`, `li o fanout`, `li o flow`. Source: `lionhub/src/lionhub/orchestration/spawn.py`

| Flag | Default | Notes |
|------|---------|-------|
| `--yolo` | false | Auto-approve provider tool calls |
| `--bypass` | false | Bypass Codex approvals and sandboxing; intended for already-isolated environments |
| `--fast` | false | Use Codex priority service tier when the account supports it |
| `-v, --verbose` | false | Stream real-time output; suppresses final print |
| `--theme {light,dark}` | none | Terminal theme |
| `--effort LEVEL` | none | Override effort; provider-specific limits are normalized or clamped. Gemini CLI folds effort into its resolved model tier; direct `gemini` API has no effort setting |
| `--cwd DIR` | none | Working directory for CLI endpoint |
| `--timeout SECONDS` | none | Hard wall-clock timeout for the whole run, an automatic continuation included; partial branches saved. Injects a `[DEADLINE]` preamble into the agent's first message so it can pace itself |
| `--invocation ID` | none | Group the session under an ID from `li invoke start` |
| `--project NAME` | auto | Override project detection from config/git metadata |

MCP servers are resolved once per launch, from the directory the command was run in:
`--mcp-config PATH` names a file, `--no-mcp-config` states that there are none, and otherwise the
nearest `.mcp.json` at or above that directory is used. On `li o fanout` and `li o flow`, each
worker is handed that result or the empty set its profile requires, so no worker starts with servers
the run did not resolve; `li agent` resolves the same way and warns when it hands a leg no servers because no
config was found. A set read from a file named with `--mcp-config` is exclusive: the agent
starts with those servers and no others. A set found by the `.mcp.json` lookup is additive and
joins the servers the provider already configures.

To silence the `li agent` warning when no MCP configuration file is found, set
`mcp.quiet_discovery` to the YAML boolean `true` in `~/.lionagi/settings.yaml`. Only the user
settings control this warning. The MCP search still starts from the directory where you ran
the command, and the provider still discovers its own configuration normally.

**Model spec**: `provider/model[-effort]` — for example
`claude/opus-4-7-high` or `codex/gpt-5.4-xhigh`. Current bare aliases include
`claude` → `claude_code/sonnet`, `codex` → `codex/gpt-5.3-codex-spark`,
`gemini-code` → `gemini_code/gemini-4-neon`, and
`pi` → `pi/gemini-2.5-flash`. Use `gemini`, without `-code`, for the direct Google
API provider rather than the Gemini CLI backend.

---

## `li agent`

One-shot agent turn or resumed conversation.

```bash
li agent [model] prompt [flags]
li agent [model] prompt --machine
```

Use `--machine` to wait for one foreground invocation and read its JSON result. A
successful read gives `run_id`, `earlier_run_ids`, `status`, `terminal` and `outcome`.
An automatic continuation puts its own run ID last, in `run_id`. A manual resume
starts a new list. Check the envelope even on a nonzero terminal exit. For example,
a recorded timeout exits 124 with `ok: true` and `status: "timed_out"`. A handled
refusal exits 0. After an allocation, look for the IDs in `error.detail` and check
`li lifecycle <run-id> --machine` before submitting work again. See the Machine mode section below for
startup exit 78.

| Arg/Flag | Default | Notes |
|----------|---------|-------|
| `model` | — | Spec or alias. Omit with `-r` or `-c`. |
| `prompt` | — | Message to send. |
| `--prompt TEXT` | none | Prompt flag alternative to positionals |
| `--prompt-file PATH` | none | Read the prompt from a file; `-` reads stdin |
| `-a, --agent NAME` | none | Profile by name. Resolves `.lionagi/agents/<NAME>/<NAME>.md` first, then legacy `.lionagi/agents/<NAME>.md`. Sets model/effort/system/yolo. |
| `-r, --resume BRANCH_ID` | none | Resume prior branch. |
| `-c, --continue-last` | false | Resume most recent branch. |
| `--preset coding` | none | Wire the coding toolkit, path guards, and coding prompt; cwd defaults to the invocation directory |
| `--form SPEC` | none | Validate a YAML/JSON work-form before making any model call, then inject its typed values |
| `--context-from REF` | none | Inject distilled context from a prior session id, branch id, run id, or file path into the new branch's first instruction (above the prompt). Repeatable — refs concatenate in argv order, sharing one budget. `cli/_context_from.py` |
| `--context-budget N` | `8000` | Total token budget (~4 chars/token) for `--context-from` content, shared across all refs. |
| `--idle-timeout SECONDS` | `LIONAGI_WORKER_IDLE_TIMEOUT` (`600`) | Stop the run as stalled (`WorkerLivenessError`) when the worker emits nothing for this long after it has started answering. `1` to `2**53 - 1`; `0` is refused. A profile's `idle_timeout` sets it for a role, and the flag wins over the profile. Raise it for a model that thinks long between outputs. It watches a CLI worker's streamed output; an API-model leg's turn is bounded by `--timeout` instead. |
| `--resume-on-timeout` | false | Resume a timed-out agent session once, within the last part of the run's deadline (see below) |
| `--completion-file PATH` | profile's `completion_marker.file` | A file under the working directory that holds the `--completion-marker` text until the task is done (see below). The path holds no control, format or surrogate character and no line or paragraph separator. |
| `--completion-marker TEXT` | profile's `completion_marker.text` | One line of at most 200 characters, holding no control, format or surrogate character and no line or paragraph separator. |
| `--max-continuations N` | profile's `completion_marker.max_continuations`, else `1` | `0` to `5`; `0` checks the marker without continuing. Refused without a completion file. |
| `--no-access` | profile's `no_access`, else off | gemini-cli only. Denies the agent, its subagents and swarm workers every file and command tool; a timer it sets is held to the same rules. It is not "no tools": web search, subagents, swarm and timers still answer, so text from the web can reach the agent. Checked with `agy` 1.6.1, which has no URL tool. The rules name tools, so a tool that a later version adds is open until a rule names it. The rule for MCP tools is set and has not been seen to act, so do not rely on it when `agy` has an MCP server set up. Refused on any other model, and together with `yolo` or `bypass` |
| `--workload light\|heavy` | profile's `workload`, else `heavy` | How the leg counts against the machine-wide agent caps and how a CLI worker is confined; see [Agent caps and workload](#agent-caps-and-workload). |

`-r` and `-c` are mutually exclusive. `--context-from` is rejected together with `-r` / `-c` (resume already carries the source context). Common flags apply.

With persistence enabled, a fresh execution records its own generation before
starting workers. Resuming a terminal branch uses its adopted persisted session
and a new generation. A separate invocation cannot resume a session that is still
running. `--resume-on-timeout` continues that same execution once: it keeps the
session and generation, waits for the parent's owned work and database close,
and starts a new diagnostic run directory through a single-use in-process handoff.

The deadline (`--timeout`, or the profile's `timeout`) bounds the whole run, the
continuation included. With `--resume-on-timeout` the first attempt gets the
deadline minus a continuation window, and the continuation gets the window. The
window is 10% of the deadline, at least 60 seconds and never more than half of
it: a 3600 s deadline splits 3240 s + 360 s, a 300 s deadline 240 s + 60 s, a
100 s deadline 50 s + 50 s. Without it the first attempt has the whole deadline.
The run's `deadline` record in `run.json` lists the two shares as `legs`. A
timed-out turn ends within 1 second of its deadline. That second does not cover
what follows the turn: stopping the provider's process after the cancel, writing
the run's final records, and with `--resume-on-timeout` the handoff to the
continuation. The handoff is spent from the continuation's window, so the
continuation's turn still ends by the run's deadline. When setup alone spends the
first attempt's share, no turn has started and there is nothing to continue: the
run ends `timed_out` without a continuation, and `-c` still names the branch it
named before.

A completion marker keeps a run going until its task is done. Each time a turn
ends normally, `li agent` reads the first 1 MiB of `--completion-file`, a relative
path under the working directory with no `..`. While the file still holds the
`--completion-marker` text, is missing, or resolves outside the working directory,
the run takes another turn on the same branch with a prompt that names the file and
the text, up to `--max-continuations` times. A run whose marker is still there after
the last one ends `completed_empty` with the reason
`run.completed_empty.marker_present` and exits 1. The continuations share the run's
deadline. `run.json` records the settings, each continuation with the state before
it, and the `final_state`; a `--notify` notice carries that state as
`completion_marker_state`. A profile sets the same three values as
`completion_marker: {file, text, max_continuations}`, and each flag wins over its
field. `li o flow` and `li o fanout` do not take these flags.

A profile that sets `completion_status: true` asks the model, in its system prompt, to
end its final message with a line of its own: `Completion: done` or
`Completion: incomplete`. When the run ends normally and the last line of its final
message reads `Completion: incomplete`, the run ends `failed` with the reason
`run.failed.ended_incomplete` and exits 1. A final message without the line reads as
done. The key is off by default, and a profile without it gets neither the request nor
the check. A run whose completion marker ends it `completed_empty` keeps that end.
Only `li agent` checks the key. A flow, fan-out, play or engine stage whose worker
profile sets it warns once per run that it has no effect there, and ends that worker
as it would any other, whatever its last line reads; a saved workflow refuses the
profile.

`--context-from` resolves the ref in order — session id, branch id, run id, then file path — erroring loudly on an unresolvable or ambiguous (2+ match) ref rather than spawning with silently-missing context. Distillation is mechanical (no LLM): a saved artifact/summary verbatim if it fits, else the initial instruction plus final assistant message, else a loudly-marked head/tail truncation.

```bash
li agent -a reviewer --bypass --context-from 20260420T110143-a1b2c3 --prompt-file review.md
```

```bash
li agent claude/sonnet "What does Branch.operate() do?"
```

```text
# output:
Branch.operate() is the universal structured operation entry point...

[to resume] li agent -r 20260420T110143-a1b2c3 "..."
```

Python equivalent: `branch.operate(instruction="...")` → [`Branch` API](api/branch.md)

Read status without starting a worker:

```bash
li agent status                         # latest agent-kind session in this project
li agent status SESSION_OR_INVOCATION   # full ID or unique prefix
li agent status SESSION_OR_INVOCATION --json
```

When a CLI provider ends a turn on an error after the turn has already delivered text, `li agent`
writes that text to standard output and exits `76` (`EX_PROTOCOL`). Standard error carries the
`<ErrorClass>: <message>` line every failed run writes, then `output is partial: the turn ended on
<ErrorClass>: <message>`. The run's status stays `failed`; its `run.json` adds `partial: true`,
and the text stays in the saved branch, so `li agent -r` resumes after it. A `--verbose` run has
already streamed the text and writes only the two lines. An error before any text keeps the
ordinary failed exit, `1`.

### Agent caps and workload

Every CLI worker (`codex`, `claude_code`, `gemini-cli`, `pi`) takes a slot before its process
starts, from `li agent`, `li o fanout`, `li o flow` or the Python API alike. Slots are lock files
under `$LIONAGI_HOME/leases/subagents/<pool>/`, so every lionagi process sharing one
`LIONAGI_HOME` counts against the same caps. With no cap set nothing is counted. ADR-0133
records the design.

| Variable | Caps | Default |
|----------|------|---------|
| `LIONAGI_MAX_SUBAGENTS` | every CLI worker | unset (no cap) |
| `LIONAGI_MAX_SUBAGENTS_HEAVY` | workers whose workload is `heavy` | unset (no cap) |
| `LIONAGI_MAX_SUBAGENTS_<ENGINE>` | one engine's workers: `CODEX`, `CLAUDE`, `GEMINI`, `PI` | unset (no cap) |
| `LIONAGI_SUBAGENT_ADMIT_WAIT_SECONDS` | how long a worker waits for a slot | `600`; `0` refuses at once |

A subscription account can carry its own cap: `max_concurrent = N` on its row in `accounts.toml`
(see [subscription accounts](internals/subscription-accounts.md)) puts every worker on that
account into the pool `account.<provider>.<name>`, capped at `N`, beside the pools above. lionagi
passes the account and its cap to the slot as `LIONAGI_SUBAGENT_ACCOUNT` and
`LIONAGI_SUBAGENT_ACCOUNT_CAP` in the worker's own environment and removes both before the worker
starts; setting them in your shell has no effect. The MCP verb `account.list` shows each account's
cap and the slots its pool holds.

`0`, empty or unset means no cap. A value that is not a whole number refuses the worker rather
than letting it start uncounted. A worker that waits out the whole window is refused with one
line naming the pool, its cap and the pids holding it, and `li agent` exits `75` (`EX_TEMPFAIL`):
the same command succeeds once a slot frees. The refusal is recorded on the run as
`SubagentAdmissionRefusedError`, a retryable provider error. A pool stays full at the smallest
cap its holders read, so a raised cap takes effect as the agents admitted under the lower one
finish.

The slot belongs to the lionagi process that started the worker and is released when the
worker's process group has ended, or when that process exits however it exits. A slot whose
recorded worker is still running counts as held even if the process that took it is gone.

An agent lionagi started cannot start another agent through lionagi. Every CLI worker starts
with `LIONAGI_AGENT_DEPTH` set over any value it would inherit: `1`, or `0` for a `li agent`
launch of a profile named in `LIONAGI_SEAT_PROFILES`. `li agent`, `li o flow`, `li o fanout` and
every CLI worker spawn refuse at once, before taking a slot, in a process that inherited a depth
of `1` or more or that runs under a process started with one. The second check covers tools an
agent starts with an environment of its own choosing, such as the MCP servers codex starts with
only the variables its config names. `li o flow --background` and the lion MCP server's agent,
flow, fan-out and play submits check in the process that is asked, before anything detaches: a
detached run checks again, but once its launcher has exited it no longer runs under the agent
that asked. For the same reason `li schedule create`, `enable`, `trigger` and `apply`, the MCP
server's schedule create, trigger and enable verbs, and `li studio` refuse inside an agent before
the Studio daemon is asked or started, since the daemon starts its runs outside the agent's
process tree.
The refusal is `NestedAgentRefusedError`, a provider error that is not retryable; `li agent` and
`li o` exit `1` with one line naming the process that carries the depth, and the MCP server
answers with a `conflict` error and starts no job. A session nobody started through
lionagi (a Claude Code or Codex session opened by hand) carries no depth and starts agents as
before, and so does an agent launched with a profile named in `LIONAGI_SEAT_PROFILES`, which
starts at depth `0`. An agent such a profile starts waits for no slot its own ancestors hold:
when they fill the pool, it is refused at once. The caps bound how many agents run; this bounds how deep they start each
other, whether or not a cap is set.

`--workload` (or a profile's `workload`) sets the class:

| Workload | Counts against | Worker confinement |
|----------|----------------|--------------------|
| `heavy` (default) | the total cap, the heavy cap and its engine cap | as configured (`--yolo`, `--bypass`, profile settings) |
| `light` | the total cap and its engine cap | per CLI, as listed below the table |

A `light` worker is confined by the CLI it runs on:

- **codex:** `--sandbox workspace-write` with no extra writable roots, no network, and the
  account's apps and plugins turned off. Settings that would lift the sandbox,
  `account_connectors` among them, are refused. The agent writes only its working directory,
  since `/tmp` and `$TMPDIR` are excluded from the sandbox's writable set, and the MCP servers
  the agent is given run outside the sandbox.
- **gemini:** `--sandbox`.
- **claude:** runs without `Edit`, `Write` and `NotebookEdit`, added to any `disallowed_tools`
  the role declares. Bash stays.
  - By default it runs in Claude Code's sandbox, which refuses Bash reads of credential
    locations and of khive's default home `~/.khive`, denies the Read tool the same locations,
    and refuses Bash writes outside the working directory and the toolchain caches. The khive
    entry is that fixed path: a khive home moved elsewhere is not looked up, so add it to the
    `child_sandbox` key's `deny_read` list.
  - The `Read(...)` deny rules in your own Claude Code settings then also refuse the child's
    commands matching files under its working directory, a virtual environment's CA bundle
    among them.
  - The `child_sandbox` key, read from the global `~/.lionagi/settings.yaml` only, adds paths,
    names per-profile exemptions or turns the sandbox off with `child_sandbox: {enabled: false}`.
  - A machine with no sandbox backend (native Windows; Linux and WSL2 without `bwrap` and
    `socat`) refuses to start the child while the sandbox is on.
  - The sandbox confines files only, so the OS keychain and the credential helpers that talk to
    it stay reachable from a child's commands, and MCP servers and hooks run outside the sandbox.
  - The Edit and Write tools are refused only the configuration later runs load, so they can
    still write outside the working directory.
  - With the sandbox off this is a tool-list boundary only: a Bash command can still write
    anywhere.
- **pi:** refused, it has no sandbox lionagi can pin.

A resumed leg (`-r`, `-c`) runs with the class this launch resolves: `--workload`, else the
profile's, else `heavy`. Resuming a `light` leg without `-a` or `--workload light` therefore runs
it `heavy`; pass the flag again to keep it light.

In `li o flow` and `li o fanout` each worker takes its own profile's class, whatever the
orchestrator's. A flow graph node's `workload` sets the class its worker counts against the caps,
and the worker is confined light when its profile's workload or the node's is `light`, heavy
otherwise: a node that lowers a `heavy` profile to `light` counts as light and is confined light,
and one that raises a `light` profile to `heavy` counts as heavy and stays confined light. A node
that sets `confinement` is refused. A `light` codex worker is given no extra writable directory, so it writes only
its artifact directory, and under `--team-mode` it is refused before it starts. An independent
agent a `light` worker asks for without naming an assignee runs on the orchestrator's engine with
the worker's class; when that engine is another one, an API model included, the request is
refused. `--retry-failed` refuses to run such an agent again, and a resume without the flag
refuses every failed node, so a run in which one failed is re-run from scratch.

`li monitor` prints the held slots per pool under its table, for example
`subagents: all 3/30, heavy 1/6, codex 2/4`, using the caps in its own environment, and
`li monitor --machine` carries the same data under `subagents`. A slot whose agent has ended
while the end of its process group could not be confirmed stays held until the process that
started the agent exits; the line counts it, as in `all 3/30 (1 cleanup pending)`, and each pool
under `subagents` reports `cleanup_pending` and `available`, the room the next admission finds.

---

### Which variables an agent inherits

A Claude Code, Codex, Antigravity or Pi agent starts with the environment of the process that
launched it, less the credentials that are not its provider's. The `child_env` key of the global
`~/.lionagi/settings.yaml` changes that to a list of names:

```yaml
child_env:
  mode: allow-list   # default: inherit
  pass: [MY_BUILD_FLAG]
```

Under `allow-list`:

- An agent is handed the listed names that are set, the names in `pass`, and the one login it signs in
  with. The list covers the shell, locale, proxy, certificate and common build tool variables, and is
  in [ADR-0041](adr/ADR-0041-agent-specification-and-branch-construction.md), Amendment 20.
- A value a Python caller sets in `agent_env` still arrives.
- A launch whose login cannot be settled does not start. The error names the variable, never its
  value. Two logins an interactive session could choose between, a proxy address with a user name in
  it, and a provider address beside a named account are examples.
- `pass` holds exact names. It cannot add a second login, a name declared in `secrets.lookup`, a Studio
  credential or a state-store setting.
- Codex is told to keep the login out of the commands it runs.
- A Claude Code launch that loads the project's settings files does not start, interactive sessions
  included. lionagi has no record yet that those files cannot send the login elsewhere. An agent
  confined by `child_sandbox` does not load them, and starts.

The key is read from the global file only: in a project file it is ignored with one warning. A
malformed value stops every agent launch.

`li doctor --child-env` shows what the mode would change before you select it. For each kind of launch,
ordinary, interactive and on each named account, it prints the login the agent would use, the names it
would no longer be handed with the reason, and what would stop it. `PROVIDER` is `antigravity`,
`claude_code`, `codex` or `pi`; without it all four are shown. `--json` prints the same as JSON. It
starts no agent and prints no value. While the mode is `inherit`, the first agent launch the list would
change logs one line that names this command.

### Signing in to the Antigravity CLI on macOS

On macOS a `gemini-cli` agent runs in a sandbox that never opens the login keychain. The Antigravity CLI
(`agy`) keeps its sign-in in the keychain when it can reach it, and an agent cannot read it there. Signed in
once with the keychain out of reach, `agy` keeps the sign-in in a file instead, and the agent can use it.

**Decide first whether you accept what that costs.** The agent can read the file, and so can every command it
runs. A `gemini-cli` agent always has network access, so a command it was tricked into running could send the
sign-in elsewhere. lionagi does not hide the file from those commands: `agy` runs them in the sandbox it reads the
file in. Do this only with an account you would hand to the agent, and not for agents that work on
code or text you do not trust. Otherwise leave the sign-in in the keychain and run `agy` yourself, outside
lionagi.

To go ahead, save this as `agy-nokeychain.sb`:

```text
(version 1)
(allow default)
(deny mach-lookup
  (global-name "com.apple.SecurityServer")
  (global-name-prefix "com.apple.securityd")
  (global-name "com.apple.secd"))
```

Then sign in under it. The command prints an address; open it, sign in, and paste the code back:

```bash
AGY_CLI_DISABLE_AUTO_UPDATE=true /usr/bin/sandbox-exec -f agy-nokeychain.sb agy login --no-browser
```

- **Run `agy` yourself under the same profile.** Started without it, `agy` can move the sign-in back to the
  keychain, and agents fail to sign in again.
- **Sign in with the `agy` that lionagi starts.** That is the first one on the `PATH` of the process that
  starts the agent, then `~/.local/bin`, `/usr/local/bin` and `/opt/homebrew/bin`. A daemon or an MCP server
  can have a shorter `PATH` than your terminal.

This was checked with `agy` 1.6.1, through the refresh of the sign-in an hour later. Another version may
keep its sign-in elsewhere.

## `li team`

Persistent inbox messaging. Teams are stored at `~/.lionagi/teams/{team_id}.json` under `fcntl.flock`.

```bash
li team create NAME -m MEMBERS
li team list     [alias: ls]
li team show TEAM
li team send CONTENT -t TEAM --to RECIPIENTS [--from NAME] [--from-op OP]
li team receive  -t TEAM [--as MEMBER]   [alias: recv]
```

### `li team create`

| Arg/Flag | Required | Notes |
|----------|----------|-------|
| `name` | yes | Team name |
| `-m, --members` | yes | Comma-separated member names |

Source: `cli/team.py`

```bash
li team create "docs-team" -m "researcher,writer,reviewer"
```

```text
# output:
Created team 'docs-team' (7fa0d9abbf5b)
  Members: researcher, writer, reviewer
  File: ~/.lionagi/teams/7fa0d9abbf5b.json
```

**list** — sorted by mtime; shows ID, name, members, and message count. **show TEAM** — all messages with timestamps and `read_by`. `TEAM` = ID, prefix, or name.

### `li team send`

| Arg/Flag | Required | Default | Notes |
|----------|----------|---------|-------|
| `content` | yes | — | Message text (positional) |
| `--team, -t` | yes | — | Team ID or name |
| `--to` | yes | — | `all` or comma-separated names |
| `--from` | no | `_cli` | Sender name |
| `--from-op` | no | none | Op id; ties signal to a specific flow invocation |

Source: `cli/team.py`

```bash
li team send "Research done — see research.md" \
  --team 7fa0d9abbf5b --to writer --from researcher --from-op o1
```

### `li team receive`

| Flag | Required | Default | Notes |
|------|----------|---------|-------|
| `--team, -t` | yes | — | Team ID or name |
| `--as` | no | none | Mark as read for this member; omit = see all |

Source: `cli/team.py`

```bash
li team receive --team 7fa0d9abbf5b --as writer
```

Python equivalent: `session.send()` / `session.receive()` → [`api/team.md`](api/team.md)

---

## `li o fanout`

Three-phase: orchestrator decomposes → N workers in parallel → optional synthesis.

```bash
li o fanout [model] prompt [flags]
```

| Flag | Default | Notes |
|------|---------|-------|
| `-a, --agent NAME` | none | Orchestrator profile. |
| `-n, --num-workers N` | 3 | Maximum number of assignments generated |
| `--workers M1,M2,...` | none | Worker model pool, assigned round-robin; excess specs warn when the pool is larger than `-n` |
| `--max-concurrent N` | 0 | Max concurrent (0 = all) |
| `--with-synthesis [MODEL]` | false | Enable synthesis; bare = orchestrator model |
| `--synthesis-prompt TEXT` | none | Override synthesis instruction |
| `--output {text,json}` | text | Output format |
| `--save DIR` | none | Write artifacts here |
| `--team-mode [NAME]` | none | Create persistent team; bare = `"fanout"` |

Source: `cli/orchestrate/__init__.py`. Common flags apply.

```bash
li o fanout claude/opus-high "Audit lionagi/session/ for stale API surface" \
  -n 3 --with-synthesis --save ./audit-out
```

```text
# output:
Phase 1: Orchestrator decomposing task into 3 agent requests...
Phase 1 done (3.2s): 3 requests generated.
Phase 2: Fanning out to 3 workers: [claude/opus, claude/opus, claude/opus]
Phase 2 done (14.1s).
Saved 3 worker results to /path/to/audit-out
Phase 3: Synthesis [claude/opus]...
Saved to /path/to/audit-out
```

Worker outputs are `worker_1.md … worker_N.md` in the artifact root. Synthesis is written to `synthesis.md`. Resume cancelled workers with `li agent -r BRANCH_ID`.

---

## `li o flow`

Auto-DAG pipeline. The orchestrator plans an initial list of `TaskAssignment`
entries with assignees, dependencies, and execution modes; the engine executes
them with dependency-aware parallelism. When reactivity is enabled, workers can
emit `SpawnRequest` follow-up work without re-running the initial planner.

```bash
li o flow [model] prompt [flags]
```

| Flag | Default | Notes |
|------|---------|-------|
| `-a, --agent NAME` | none | Orchestrator profile. Resolves `.lionagi/agents/<NAME>/<NAME>.md` first, then legacy `.lionagi/agents/<NAME>.md`. |
| `-f, --file PATH` | none | Load flow spec from YAML/JSON file. File values are defaults; CLI flags override. |
| `-p, --playbook NAME` | none | Resolve a project-local, user-global, or trusted-plugin playbook. Declared args are injected as additional flags. |
| `--with-synthesis [MODEL]` | false | Final synthesis after all ops |
| `--max-concurrent N` | 0 | Max concurrent agents per phase (0 = all) |
| `--max-agents N` | 0 | Shared cap for planned and reactive ops (`0` = no shared ceiling; reactive spawns are capped at 20) |
| `--dry-run` | false | Plan DAG and print; no execution |
| `--show-graph` | false | Render DAG as matplotlib PNG into `--save` dir |
| `--bare` | false | Ignore agent profiles; all workers use CLI model |
| `--background` | false | Subprocess run; requires `--save`; writes `<save>/flow.log` and prints the monitorable session ID |
| `--output {text,json}` | text | Output format |
| `--save DIR` | none | Artifact dir; required for `--background` |
| `--team-mode [NAME]` | none | Create a FRESH team every invocation (new UUID). Bare = `"flow"`. |
| `--team-attach NAME` | none | Upsert: attach to existing team by NAME (preserving message history) or create if missing. Mutex with `--team-mode`. |
| `--team-max-rounds N` | `2` | Extra reactive wake-up rounds for unread teammate messages after active workers finish |
| `--workers M1,M2,...` | none | Mixed worker model pool; preserves each role's profile and overrides model routing |
| `--pack PATH` | none | Per-role routing pack used when `--workers` is absent |
| `--max-ops N` | `0` | Limit on planned and spawned operations in the run's graph. Children replaced by a retried parent stop counting on the next resume. `0` sets no shared cap and limits reactive spawns to 20. `--max-agents` is deprecated. |
| `--reactive MODE` | `all` | Roles allowed to emit `SpawnRequest`: `all`, `off`, or a comma-separated role list |
| `--deadline-grace SECONDS` | none | With a positive `--timeout`, give work already started up to this many additional seconds to finish and save. Accepts finite, nonnegative numbers, including zero. |
| `--resume ID` | none | Restart a checkpointed flow without re-planning. Reuses the saved timeout and grace. |
| `--allow-degraded-context` | false | Permit resumed inherited-context operations to run with empty predecessor history |
| `--retry-failed` | false | Re-run the ops a resumed checkpoint recorded as failed, instead of refusing; their reactive children from the superseded attempt are dropped |
| `--notify CMD` | none | Run a terminal callback template with status/invocation payload values |

`-f` and `-p` are mutually exclusive. `--team-mode` and `--team-attach` are mutually exclusive. Source: `cli/orchestrate/__init__.py`. `--background` re-invokes `python -m lionhub.serve.cli` without itself. Common flags apply.

### A cutoff for active work

```bash
li o flow --timeout 600 --deadline-grace 30 "Summarize the reports"
li play review --timeout 600 --deadline-grace 0
```

The first command stops starting assignments after 600 seconds and stops waiting
for results after 630 seconds. The clock starts once live setup finishes.
The same cutoff applies to the planner, retries, every worker, written graphs
and final synthesis. Output can reset an idle timer. It cannot extend the cutoff.
The second command gives active work no extra time. A result first observed
at the cutoff is late. Omitting the flag keeps the existing timeout behavior.

At the cutoff the run requests cancellation and records what it observed under
`flow_deadline` in `run.json`. An unresolved call has an unknown outcome.
A timeout exits 124. A known operation or storage failure exits 1.
A blocked event loop can delay the decision. Cleanup and final recording can
delay process exit. Provider limits can end a call earlier.

Check the run and any external effects before explicitly resuming. A verified
checkpoint can replay an unfinished call and repeat its effects. There is no
automatic retry of an unknown result. A missing plan or an unconfirmed final
write gives no assurance of a usable checkpoint.

### Team lifecycle summary

| Goal | Flag | Behavior |
|------|------|----------|
| One-off parallel workers, no shared history | `--team-mode [NAME]` | New UUID every invocation. Messages posted; team discarded conceptually. |
| Persistent thread across invocations | `--team-attach NAME` | First call creates; subsequent calls attach to the same team (same UUID, same history). No pre-step required — you never have to `li team create` first. |

```bash
li o flow claude/opus "Write and test a CLI arg parser for a new subcommand" \
  --save ./parser-work --with-synthesis
```

Use `--dry-run` to inspect assignments, dependencies, and resolved model/mode
routing before running. Artifact directories are `<save>/{agent_id}/`. Python
equivalent: `Builder` + `Session.flow()` → [`api/flow.md`](api/flow.md)

Checkpoint resume and live control are intentionally separate:

```bash
li o flow --resume RUN_OR_SESSION_ID      # prior process ended; replay checkpoint
li o ctl resume RUN_OR_SESSION_ID         # process is alive but paused
```

### `li o ctl`

Address read/control operations to a durable ID:

```bash
li o ctl status ID
li o ctl pause ID
li o ctl resume ID
li o ctl msg ID "Prioritize correctness over breadth"
```

`status` reads sessions, invocations, plays, and branch-backed sessions. `pause`,
`resume`, and `msg` queue control for a running flow; `msg` is available for flows
using context-mode operator steering. Use `li o ctl SUBCOMMAND --help` for the
command-specific ID and JSON options.

Foreground flows print `Session: <full ID>` after recording the session, before
planning. Background launch prints the full session ID assigned to its child.
Control actions accept an exact recorded session, invocation, play or run ID, an
unambiguous 8-character hex prefix, or an unambiguous prefix of a run ID (the ID
`li agent` prints) that reaches the `T` after its date, such as `20260801T0201`.
Any other string is looked up as an exact id first; a string shorter than eight
characters or carrying a non-hex character is treated as a prefix only when it
reaches that `T` and begins a recorded run ID, and one that begins both a run ID
and another ID is refused as ambiguous. A run-id prefix that stops short of the
`T`, such as `2` or `2026`, therefore cannot act on a run; an eight-character
hex string is read as a printed id prefix, so `20260801` acts on the session
whose printed id it begins, exactly as any other eight-hex prefix does — unless
a recorded run id also begins with those eight digits, which makes the string
ambiguous and refused. Shorter prefixes remain available to `status`, which does
not act on a run. An exact
stored ID need not be a UUID. `--invocation` must name an existing invocation
registered with `li invoke start`; unknown values fail before flow
setup/planning or background launch, rather than silently disabling persistence.
Both `li o flow` and `li o fanout` check it before anything is spawned. The flag
does not register an alias.

While a flow is waiting for DAG execution, controls are deferred until its DAG
execution poller starts, including pre-planning, graph construction and resumed
run windows. The poller checks about every two seconds during DAG execution;
this is not a delivery deadline or a guarantee before the first operation.
Controls will not be applied after the poller stops. Flows whose poller has
stopped, and older flows without control-delivery tracking, refuse new controls.
The stop marker is published before the poll loop stops, and enqueue re-checks it
in the same statement that inserts the control, so a run that has lost its poller
refuses rather than queueing against a consumer that is gone. A control admitted
just before the marker lands can miss the last poll; when the run's teardown
writes its terminal status, every control still queued and unclaimed is closed as
rejected rather than left pending. Teardown also closes them if a later teardown
step fails after that status write. That teardown path closes the flow/play
queue: a process killed outright runs no teardown, and neither `li kill` nor a
reaper sweeps the queue, so a control queued in that window stays pending and
`li o ctl status`
renders it as never landed. `li o ctl resolve` closes only a row a consumer
claimed and never reported back. Marker writes are best-effort: a failed
stop-marker write can leave a stale active marker, so enqueue is never a delivery
guarantee. Check `status` for application.

Pause/resume acts at operation boundaries before the concurrency limiter.
Operations already past the pause gate, including those waiting for limiter
capacity, may still start; running operations are not interrupted. Messages affect
only operations prepared after delivery and are rejected if none remain pending.
Applied pause/resume writes `paused`/`executing` with one retry after a phase-write
failure; repeated write failure can leave telemetry stale. The paths that end a
flow run clear `current_phase` in the same statement as the terminal status; a
legacy or out-of-band terminal row can keep a stored phase, and reads hide one on
a terminal row. Flow runs are sessions: use
`li monitor --type session`, or `--type invocation` for registered invocations.

---

## Playbooks (`-f`, `-p`, `li play`)

A **playbook** is the declarative tier of orchestration: a reusable YAML input
to the flow planner. It is not the plan itself. Each invocation combines the
playbook with that run's input, the orchestrator produces a run-specific
FlowPlan, and each plan assignment becomes a branch-bound FlowOp. Source:
`lionhub/src/lionhub/orchestration/patterns.py` and `cli/orchestrate/flow.py`.

Bare names resolve project-local `.lionagi/playbooks/` first, then user-global
`~/.lionagi/playbooks/`, then active trusted plugins. Use `<plugin>/<name>` to
select a plugin playbook explicitly.

A project-local playbook that hides a user-global one of the same name still
wins, with a warning naming both files. `global/<name>` runs the user-global
file instead. The run's session record keeps the file that ran
(`playbook_path`) and, when it hid one, the global file (`playbook_shadowed`)
in its node metadata, for `li play` and `play.submit` alike. An active plugin
named `global` that declares `<name>` keeps the `global/<name>` token.

### Playbook YAML shape

```yaml
description: Parametric audit pattern    # shown by `li play NAME --help`
argument-hint: '[--mode MODE]'           # used only when `args:` is absent

model: claude-code/opus-4-7
agent: orchestrator
effort: high
max_ops: 6
reactive: "off"

args:                       # typed schema; becomes real CLI flags
  mode:
    type: str               # str | int | float | bool
    default: dry
    help: "audit mode: dry | security | dead-code"

prompt: |
  Run a {mode} audit of {input}. Cite source evidence for every finding.
```

A template fills each `{identifier}` once. Legacy playbooks warn about an undeclared or unbound placeholder and preserve its text. Add `strict_args: true` to refuse an undeclared or unbound placeholder before execution. Strict playbooks retain the existing `str`, `int`, `float`, and `bool` argument types and defaults. `{input}` names the positional argument. A supplied empty string, zero or false is a bound argument.

A playbook carries two kinds of key, read by different code.

**Runtime fields** configure the flow: `model`, `agent`, `effort`, `prompt`,
`workers`, `max_ops`, deprecated `max_agents`, `with_synthesis`, `bare`,
`dry_run`, `show_graph`, `strict_args`, `save`, `team_mode`, `team_attach`, `reactive`, and
`artifacts`. `_validate_spec_fields` in `cli/orchestrate/__init__.py` checks
the type and bounds of whichever of these are present. It is a type check, not
a field list: it does not enumerate a closed set and does not reject unknown
keys. See the [orchestration guide](guides/orchestration.md#playbook-field-reference)
for types, bounds, and runtime effects. Quote `reactive: "off"`; bare YAML
`off` is a boolean, but the loader requires this field to be a string.

**Declaration fields** describe the playbook's own interface: `description`,
`args`, and `argument-hint`. They are read on a separate path. `args` is
checked by `_validate_args_schema`, which fails the run on a malformed schema,
and is turned into parser flags by `inject_playbook_schema_into_parser`. When
`args` is absent, `argument-hint` is parsed into the same schema shape by
`parse_argument_hint`. The discovered playbook name comes from the filename.

### Template interpolation

Inside `prompt:`, three rules:

1. `{input}` → the positional prompt text passed on the CLI.
2. `{arg_name}` → a declared arg (CLI override beats playbook default).
3. If the template has no `{...}` placeholders, the positional text is
   appended after a blank line.

### Prepare for strict argument checks on forwarded runs

A future release will reject undeclared or unbound playbook placeholders
before model work. These paths will enforce the checks even with
`strict_args: false`.

- MCP `play.submit` and `flow.submit` with a playbook or file
- Daemon launches, Studio Operator `launch_playbook`, schedules, chains
  and worker tasks, including forwarded `flow_yaml` files
- Any run with a non-null `github_pr`, including a local run

Other direct `li play`, `li o flow -p` and `li o flow -f` runs will keep
honoring the playbook's `strict_args` setting and its default of `false`.

1. Declare each custom placeholder under `args` with its type (`str`,
   `int`, `float` or `bool`). Supply a value or a suitable default for each.
   In the audit example, `{mode}` defaults to `dry`.
2. Supply positional text for `{input}`. For a file that runs without
   positional text, use a declared argument with a default instead.
   Only a pull request run supplies `{pr_meta}` and `{pr_diff}`.
3. Test with `strict_args: true` at the top level of the playbook. Try
   each launch path with overrides and defaults. Omit a required value
   and check that the run stops. Verify that `false`, `0` and `""` reach
   the prompt as intended. Some launchers currently omit false flags
   or empty inputs.

If an existing schedule stored an explicit `false` for a boolean argument
whose default is `true`, the playbook will run with `false`.

If `li schedule apply --dry-run` reports an empty stored `action_prompt`,
add `prompt: ""` under the playbook's `target` to preserve that input
without rewriting the row.

Binding checks names and values. Keep model and tool permissions limited
because supplied text can still influence the model.

### Invocation

```bash
# Long form
li o flow -p audit --mode security "the auth service"

# Sugar
li play audit --mode security "the auth service"
li play list                        # list all discovered playbooks
li play audit --help                # show description, declared args, and usage
li play check audit                 # validate declared playbook artifacts/dependencies
li play status [ID]                 # latest play/flow status, or one durable ID
li play --resume ID                 # resume a checkpointed flow
```

### `li play list`

Lists project-local, user-global, and active trusted-plugin playbooks. Plugin
entries are namespaced as `<plugin>/<name>`.

```bash
li play list
```

### `li play NAME --help`

Prints the playbook's `description`, a usage line built from `argument-hint`
when one is declared, and an `Arguments:` block listing each declared arg with
its type and default.

```bash
li play audit --help
```

`--help` is checked before any flags are forwarded to `li o flow`, so it never starts execution.

### Submission is not validation

`play.submit` returns an allocated run ID after spawning the CLI child. The
child then loads the playbook and calls `_validate_spec_fields`; a run ID is
therefore a handle, not proof that the YAML is valid or that a result exists.
Read it with `job.status` and `job.output`. Source: `lionhub/src/lionhub/serve/mcp/jobs.py` and
`cli/orchestrate/__init__.py`.

### Ad-hoc specs (`-f`)

For one-off specs not worth installing globally:

```bash
li o flow -f ./my-spec.yaml "target"
```

`-f` takes an absolute or relative path. `-p` takes a discovered bare name or
an explicit `<plugin>/<name>` token. They are mutually exclusive.

The [orchestration guide](guides/orchestration.md#a-complete-example) follows one
playbook through its FlowPlan and a single FlowOp.

---

## Skills (`li skill`)

A **skill** is static reference content the agent pulls on demand. Format
is identical to Claude Code skills — you can symlink one source file into
both `~/.claude/skills/<name>/SKILL.md` and
`~/.lionagi/skills/<name>/SKILL.md`.

```text
~/.lionagi/skills/commit/SKILL.md
```

```markdown
---
name: commit
description: Conventional Commits style guide + safety rules.
---

# Commit conventions

... body ...
```

### Commands

```bash
li skill NAME          # print body (post-frontmatter) to stdout
li skill list          # list installed skills
li skill show NAME     # print full file (frontmatter + body)
```

An orchestrator agent can shell out to `li skill <name>`, capture stdout,
and inject the result into its own context — no extra protocol required.

See the [skill examples](https://github.com/ohdearquant/lionagi/tree/main/examples/skills)
for templates.

---

## `li monitor`

Observe play/agent/run progress in real time. Replaces fragile file-polling and
log-tailing with a single surface. Source: `cli/monitor.py` (`add_monitor_subparser`).
Alias: `li mon`.

```bash
li monitor                      # table of all running entities
li monitor <id>                 # detail view for one run/play/agent/invocation
li monitor --watch              # live-refresh table
li monitor --watch <id>         # live-refresh detail view
li monitor --since 1h           # entities updated in the last hour, including terminal rows
li monitor --type session       # filter table by entity type
li monitor --type command --since 1h  # recent command actions, including failed fires
li monitor --project myproject  # filter sessions by project
```

| Arg/Flag | Default | Notes |
|----------|---------|-------|
| `id` | none | Entity ID or prefix; omit for the table view |
| `-w, --watch` | false | Live-refresh every `--refresh` seconds |
| `--refresh SECS` | 2 | Refresh interval for `--watch` |
| `--since WINDOW` | active entities only | Time window: `30m`, `1h`, `2d`; includes terminal rows updated in the window |
| `-t, --type` | none | One of `session`, `invocation`, `show`, `play`, `command`. `command` narrows to invocations launched as a command action |
| `-p, --project` | none | Filter sessions by project name |

Flow runs are sessions: use `--type session`, even when the table's `type` column
labels the row `flow`. Use `--type invocation` for records registered through
`li invoke start`. `flow` is not a supported `--type` value.

A session detail view includes a `khive injection` block when an opted-in profile recorded
non-zero recall, injection, failure, degradation, or writeback counters. `degraded_turns`
distinguishes a provider-contained transport failure from a successful recall that returned no
context. The block contains aggregate counts, not injected source text.

For scripts, use a waiter instead of scraping the watch display:

```bash
li wait SESSION_ID PLAY_ID                 # any durable entity kinds; mixed IDs allowed
li wait ID_A,ID_B --interval 2

li monitor run SCHEDULE_RUN_ID             # follows on_success/on_fail children by default
li monitor run SCHEDULE_RUN_ID --no-chain  # wait for only the literal ID
li monitor run SCHEDULE_RUN_ID --follow    # keep watching for later schedule runs
li monitor run SCHEDULE_RUN_ID --max-wait 0
```

`li wait` accepts run, session, play, flow-invocation, and scheduled-run IDs or
unique prefixes. `li monitor run` follows a watched run's scheduler chain by
default; `--no-chain` disables that behavior. After the initial set drains,
`--follow` keeps the monitor open and prints newly created schedule runs. The
initial wait defaults to a bounded 900 seconds.

---

## `li kill`

Terminate a running entity by id, or sweep stale entities whose OS process is
already dead. Source: `cli/kill.py` (`add_kill_subparser`).

```bash
li kill abc123                        # kill by id prefix
li kill <session-id>                  # stop a worker process
li kill abc123 --reason 'stuck'
li kill abc123 --recursive            # kill + direct children (session -> invocation)
li kill abc123 --recursive --dry-run  # preview the targets and signals
li kill --all-stale                   # sweep dead-PID sessions/invocations
li kill --all-stale --threshold 3600  # only rows older than 1h
li kill --all-stale --dry-run
li kill abc123 --resolve-quarantine failed --reason 'investigated'
```

| Arg/Flag | Default | Notes |
|----------|---------|-------|
| `id` | none | Run, session, invocation, play, or show ID or unambiguous prefix |
| `--reason` | `""` | Recorded in `status_transitions`; required for a quarantine disposition |
| `--recursive` | false | Also kill direct child entities |
| `--all-stale` | false | Sweep stale sessions/invocations (and their child-derived plays/shows) |
| `--threshold SECS` | 3600 | Only sweep entities started more than this long ago |
| `--dry-run` | false | Preview one ID or the stale sweep without signalling or recording cancellation |
| `--resolve-quarantine {failed,aborted,cancelled}` | none | Record an investigated disposition for one quarantined session or invocation without signalling its PID |
| `--grace SECS` | 5.0 | Wait after SIGTERM before escalating to SIGKILL |

**Scheduled commands.** Use the invocation ID to stop a scheduled command.
A verified local command process group receives SIGTERM. After the grace
period the CLI can send SIGKILL if the group still has a verified member.
An older invocation with no recorded PID reports `no_pid`. The stale sweep
cancels a stale PID-less invocation if the row has stayed unchanged since the
sweep read it. For a recorded command group, the sweep cancels only after it
verifies the group is empty. When complete identity markers bind an
unverifiable group to this host and boot, the sweep records a quarantine
observation and leaves the invocation running. A verified live group clears
its observations. A dry run previews cancellations and leaves quarantine
records unchanged.

**Single-ID preview.** `li kill <id> --dry-run` shows the targets in kill
order, including those reached through `--recursive`. It displays the
verified PID or process group and the planned signals, or the current reason
for sending no signal. The preview leaves state and run manifests untouched.

**Unverifiable process identities.** When a stale sweep cannot inspect a locally
recorded process, it leaves the row running and records the observation. Three
consecutive unverifiable observations of the same bound process identity mark the
row as quarantined; the sweep summary and `li monitor` show this state. A verified
live observation clears the evidence, and a changed recorded identity starts a new
observation history. PID information found only in a `.pid` file or `run.json`
cannot be bound to the row and is reported without recording quarantine.

After investigating, an operator can select `failed`, `aborted`, or `cancelled`
with `--resolve-quarantine` and a non-empty `--reason`. This records the
operator's disposition and never signals the process. The command rechecks the
identity and refuses if the row changed or the process can now be verified; use
normal `li kill` in that case. If a PID changes away and back between observations
without any sweep seeing the intermediate identity, those observations cannot
reveal the change.

**`--recursive` scope boundary.** Recursion only reaches PID-bearing workers,
and an orchestrator row reaches them only through a link it recorded:

- Killing a **play** reaches its worker chain only if the play row records the
  session it started, in `plays.session_id`. One path binds that column: the
  Studio show importer, which resolves the session by name when it mirrors a
  show directory. A play created by a live run leaves it unset, and a worker
  session stores no play reference either, so there is no key to resolve those
  workers by. In that case the kill marks the play row `blocked`, prints an
  error saying no worker was stopped, and **exits 1** — a play kill never
  reports success it did not achieve. Kill the worker session ids directly
  (`li monitor` lists them). `--recursive` is not needed for either case: a
  play row carries no PID of its own, so resolving its workers is the kill.
- Killing a **session** with `--recursive` also cancels its linked invocation.
- Killing an **active show** marks the show `aborted`. It does not stop the
  show's plays or workers, even with `--recursive`.

To stop everything under a show, kill the play id or session id directly
(`li monitor <show-id>` lists its plays). `--all-stale` covers the abandoned
case only as far as the recorded links allow: a play older than `--threshold`
whose recorded worker session has gone terminal is marked `blocked`; a play
that records no worker session is left alone, because age by itself cannot
tell an abandoned play from one still doing hours of work. The sweep prints
one line naming how many rows it skipped for that reason, and reports them as
`skipped_unlinked_plays` in its closing counts. A show row is marked `aborted`
only once it is older than `--threshold` **and** all of its plays are terminal.

---

## `li invoke`

Group the sessions a skill spawns (e.g. `/show`, `/codex-pr-review`) into one parent
invocation record, so the runs list and Studio dashboard collapse "14 sessions" into a
single row. Opt-in — sessions spawned without `--invocation` behave exactly as before.
See the [CLI internals](internals/cli.md#invokepy-invocation-records). Source:
`cli/invoke.py`.

```bash
INV=$(li invoke start --skill show --prompt "resolve lionagi issues")
li play backend  ... --invocation "$INV"
li play frontend ... --invocation "$INV"
li invoke end "$INV" --status completed
```

| Subcommand | Flags | Notes |
|------------|-------|-------|
| `start` | `--skill` (required), `--plugin`, `--prompt`, `--metadata` | Opens an invocation; prints its id to stdout |
| `end ID` | `--status` (default `completed`), `--metadata` | Closes it with a canonical terminal status |
| `list` | `--skill`, `--status`, `--limit` (default 20) | Lists recent invocations |

`end` closes a *running* invocation, and it records `--metadata` on a row an
earlier close already put in the requested status: that same-status close merges
the payload without moving the stored status or end time, and exits 0; the same
close with no `--metadata` also exits 0, since there is nothing left to record.
`--metadata` merges key by key into the invocation's stored metadata, and the
merge runs inside the store's own write, so a payload another closer records in
between is merged with rather than overwritten and both closes keep their keys.
Keys merge per RFC 7396: a nested object merges into the stored object, a key set
to `null` is removed, and an array or scalar replaces the stored value. A stored
value that is not an object (an old row whose metadata is a bare string, for
instance) is kept under `_discarded_node_metadata`. An `end` that names a
*different* status than the stored one — the row was cancelled, reaped, or closed
by a sibling launch while the work ran — records neither the requested `--status`
nor its `--metadata`. That refusal is reported on stderr and **exits 1**, and the
stored status another writer recorded is left exactly as it is. The status write
and the metadata merge are separate writes in that order, so a reader can see the
terminal status a moment before the closer's metadata lands. Treat a zero exit as
proof the status and metadata were saved.

---

## `li hooks`

Import an existing Claude Code or Codex hooks configuration into this project's
`.lionagi/settings.yaml` `hooks_external:` block, then record trust for the imported
commands so they are allowed to execute. Trust is hash-pinned: approval is recorded
against the content-hashed argv, so a command that changes after import must be
re-approved before it runs. Source: `cli/hooks.py`.

```bash
li hooks import claude                   # reads .claude/settings.json
li hooks import codex .codex/hooks.json  # explicit config path
li hooks trust                           # review and approve pending commands
li hooks trust --yes                     # record trust without the prompt
li hooks trust --project                 # let `li hooks run` read this project's settings
li hooks run PreToolUse --harness claude # answer a hook event read from stdin
```

| Subcommand | Flags | Notes |
|------------|-------|-------|
| `import SOURCE [PATH]` | `--cwd` | `SOURCE` is `claude` or `codex`; `PATH` defaults to `.claude/settings.json` or `.codex/hooks.json` |
| `trust` | `--cwd`, `--yes`, `--from`, `--format`, `--project` | Lists pending imported hook commands and records approval (content-hashed argv). `--project` instead records the project's `.lionagi/settings.yaml` (resolved path and SHA-256) for `li hooks run` |
| `run EVENT` | `--harness`, `--cwd`, `--deadline` | Runs the `hooks_external` entries for `EVENT` and answers the harness once; see below |

### `li hooks run`

`li hooks run` is the other direction of the same registry: a Claude Code or Codex session runs
lionagi's `hooks_external` entries as its own hooks (ADR-0048 Amendment 3). Register it once in
the harness's user settings, one command per event, for example in Claude Code:

```json
{
  "hooks": {
    "PreToolUse": [
      {"matcher": "*", "hooks": [{"type": "command",
        "command": "li hooks run PreToolUse --harness claude || exit 2"}]}
    ],
    "Stop": [
      {"hooks": [{"type": "command", "command": "li hooks run Stop --harness claude"}]}
    ]
  }
}
```

- The envelope is read on stdin. Entries for the event run one at a time, global settings first,
  then the project's. Every event the harness sends is accepted.
- The project's `.lionagi/settings.yaml` takes part only after `li hooks trust --project`, and only
  while its content is the content trusted. Otherwise it is left out and named on stderr.
- An entry declares `direction: agent`, `harness` or `both` (default `both`); `li hooks run` skips
  `agent` entries and lionagi's own runtime skips `harness` entries. An entry for an event lionagi
  has no hook point for, such as `Stop`, declares `direction: harness`.
- An entry that exits non-zero other than 2, times out or prints more than 1 MiB of stdout fails.
  It declares `on_failure: allow` (skipped and named, the default) or `block` (a refusal).
- An imported entry not approved with `li hooks trust`, or whose program changed since, does not
  run, whatever its `on_failure`: on `PreToolUse` and `UserPromptSubmit` it is a refusal naming
  the command, on other events it is skipped and named.
- Exit 2, `decision: block`, `permissionDecision: deny` or `continue: false` stops the chain of
  entries. Otherwise on `PreToolUse` an ask outranks an allow, and an allow carries the last
  `updatedInput`. Context is joined up to 256 KiB.
- `li` relays the answer. The harness decides whether the tool runs. In a `PreToolUse` check
  with **Codex CLI 0.177.1**, only `permissionDecision: deny` stopped the command among the
  replies tested. With `permissionDecision: ask` or `continue: false` the original command ran.
  With `permissionDecision: allow` and `updatedInput` the replacement ran instead. These results
  apply only to **Codex CLI 0.177.1**.
- `--deadline` (default 50 seconds) bounds the whole dispatch and stays below the harness's own
  timeout for the command. An entry the deadline stops is a failure under its own `on_failure`.
- On `PreToolUse` the command exits only 0 or 2; the `|| exit 2` above covers a `li` that cannot
  start. Its own failure answers deny there; with `LIONAGI_HOOKS_DISPATCH_FAIL_OPEN=1` it answers
  no decision instead, never an allow, so the harness's own permission flow decides. On other
  events its own failure exits 1.
- Each entry's environment carries `LIONAGI_HOOK_HARNESS`, `LIONAGI_HOOK_WINDOW` and
  `LIONAGI_HOOK_FIRST_IN_WINDOW`, so an entry can act once per context window. A window ends at a
  `SessionStart` from compaction or `/clear`. Only the SHA-256 of the session id is kept, under
  `hook_sessions/` in the lionagi home. When that record cannot be kept, entries still run, as the
  first in their window, and the fault is named once on stderr.
- Entries also see `LIONAGI_HOOKS_DISPATCHING`, the SHA-256 of the session id. A `li hooks run`
  started with it for that same session answers nothing, so an entry that starts the dispatcher
  again ends there; another session started from an entry dispatches normally. With no session
  id in the envelope the mark is `no-session`, and a nested `li hooks run` whose envelope has none
  either fails as its own failure and runs no entry. `li hooks import` rejects a hook whose command
  is `li hooks run`.

---

## `li lionagi-dir`

A project's `.lionagi` directory supplies agent profiles, playbooks and a settings
layer. With this in `~/.lionagi/settings.yaml`:

```yaml
lionagi_dir_trust:
  gate: mcp
```

every job the MCP server starts takes those files only from a `.lionagi` directory
recorded with `li lionagi-dir trust`. An untrusted one is refused, naming the file;
the run never skips the file and carries on without it. Trust is of the resolved
path, so files added or edited there later are used as they are. The user-level
`~/.lionagi` is never gated. Without the setting (or with `gate: off`) nothing is
checked. Source: `cli/lionagi_dir.py`.

```bash
li lionagi-dir trust                # list what ./.lionagi supplies, then ask
li lionagi-dir trust ../other --yes # record without the prompt
li lionagi-dir untrust              # remove ./.lionagi from the record
li lionagi-dir list                 # the trusted directories
```

| Subcommand | Flags | Notes |
|------------|-------|-------|
| `trust [DIR]` | `--yes` | Lists every profile (with its model, bypass, MCP, account and containment fields), playbook and notify setting in `DIR/.lionagi`, then records its resolved path |
| `untrust [DIR]` | | Removes `DIR/.lionagi` from the record |
| `list` | | Prints each trusted directory, marking any that no longer exist |

`trust` refuses inside a job the MCP server started, so a run cannot trust its own
files; `li hooks trust` and `li plugin trust` refuse there too.

---

## `li mcp`

Serve an [MCP](https://modelcontextprotocol.io) server over stdio. The server is
a control plane over this CLI: it submits `li` runs as **detached background
jobs** and answers questions about them, so a submit returns a `run_id`
immediately instead of blocking and the run keeps going in its own process
group, surviving an MCP-server restart. Requires Python 3.11 or later and the
`mcp` extra (`pip install "lionagi[mcp]"`). Source: `lionhub/src/lionhub/serve/mcp/`.

```bash
li mcp            # serve over stdio (same as: python -m lionhub.serve.mcp)
```

The server advertises a **single** tool, `request`, and every operation is a
namespaced verb passed to it. Seeing one entry in a client's `tools/list` is
correct. Call `request` with `help=true` for the catalog of verbs.

Register it with any MCP client (e.g. an `.mcp.json`). The key here is the local
name your client uses to launch the server; the name the server reports over the
protocol is `lion`:

```json
{
  "mcpServers": {
    "lion": { "command": "li", "args": ["mcp"] }
  }
}
```

Job records live under `~/.lionagi/mcp/jobs/<run_id>/`; the authoritative run
state is the CLI's own `~/.lionagi/runs/<run_id>/`. In `job.status`, the
top-level `status` is authoritative: the embedded `run` manifest is advisory and
its own `status` may lag.

The verb catalog, the `request` result contract, and a worked submit-and-poll
example are in the [MCP server reference](reference/mcp-server.md).

### When a run's process is gone and nothing recorded how it came out

A background run normally records its own end: the CLI's terminal hook writes it,
and a run stopped by `li kill` leaves it in the lifecycle store, which the server
caches onto the job record. A run whose process dies before either of those
happens leaves nothing behind at all — no surviving producer can ever write its
end.

Where an observation *positively establishes* that the run's process is gone —
the recorded pid holds no process, it disappears between two probes, or a live
process holds the number and started at a different time, so it is a different
process — `job.status`, `job.list` and `job.wait` record that end themselves and
then report it:

| Field | Value |
|-------|-------|
| `terminal` | `true` |
| `outcome` | `indeterminate` |
| `reason_code` | `process_gone_without_outcome` |
| `reason_detail` | `terminal_write_lost`, `persistence_degraded`, `signal_persistence_degraded` or `null` |
| `terminal_source` | `mcp_orphan_reaper` |

`outcome: "indeterminate"` means the process is conclusively gone and **no authoritative
outcome was reported**. It does not mean the work failed: the run may well have
finished what it was doing before it died, and nothing survived to say either
way. `failed` stays reserved for a reported terminal status classified as a
failure, and a caller may retry a `failed` run under its own policy. **Do not
automatically retry such a run** — an external side effect it never got to
report may already have committed.

`terminal_source` says what wrote the end: `cli_terminal_hook` (the run's own
terminal hook), `lifecycle_cache` (an end read back from the lifecycle store),
`spawn_failure` (the spawn was caught failing), `mcp_kill` (the run was killed
through this server), or `mcp_orphan_reaper` (this server, from the conclusive
observation above). It is null on records written before the field existed.

For a run ended this way, **`finished_at` is when the loss was established and recorded,
not when the process exited** — nothing surviving can report that instant. Any
duration derived from it is therefore an **upper bound** on how long the run
actually ran.

`liveness_conclusion` on `job.status` says what the observation established:
`process_gone`, `alive`, or `unknown`. Only `process_gone` can end a run.
`unknown` — a pid the OS cannot be asked about, a denied or unreadable identity
probe — never does, and such a run stays non-terminal and advisory
(`possibly_orphaned`), reported by `job.wait` under `stopped_without_end`.

`job.wait`'s **`all_terminal` means every valid requested run has a recorded
end**, including runs whose outcome is `indeterminate`. It does not mean every run
succeeded or reported an outcome; read each entry's `outcome` for that.

### Terminal notices

When a background run finishes, the server records its terminal status and, if a
delivery command is configured, runs it — on **every** terminal state, including
failure and kill. Nothing is configured out of the box, so the default is no
notice. The command is an argv list run directly (never through a shell); the
placeholders `{run_id}`, `{status}` and `{target}` are substituted into its
arguments, `{sender}` names the actor signing the notice, and `{reason_code}`
carries the run's terminal reason when one was recorded (empty when none was).
Every field is also offered as one JSON object on stdin, together with the run's
`label` and the finer `reason_detail`. Those two are text the server did not
choose, so they reach the command on stdin only: a command whose arguments name
`{label}` or `{reason_detail}` is not run, and its outcome records
`delivery_command_takes_free_text_in_argv` with the placeholders it named.

Configure the command once via lionagi's own `notify.on_terminal` setting
(`~/.lionagi/settings.yaml` or a project `.lionagi/settings.yaml`):

```yaml
notify:
  on_terminal:
    adapter:
      kind: exec
      argv: ["/usr/local/bin/notify-run", "{run_id}", "{status}", "{target}"]
```

Or per submit: `notify_command` overrides the delivery command for one run (a
JSON argv list), `notify_seat` fills the `{target}` placeholder, and
`notify_sender` fills `{sender}`, naming the actor signing the notice. A
`notify_seat` must be one plain argument: no whitespace, control or format
character, quote, backtick or backslash, and not starting with `-`; any other
value is refused at submit. An empty `notify_seat` means no target, as an absent
one does. The delivery command runs with no shell, so a
notifier that passes the value on to a shell must quote it. `correlation_id` is a value of
the caller's own: the job handle and every terminal notice for the run return it
unchanged in the `correlation_id` field, the same field a CLI run started with
`--correlation-id` uses. It is at most 200 characters and never empty, and a
resumed flow keeps it unless the resume passes its own. It carries no attestation
and is stored in the job record, on the child's argv and in the notice
environment, so it must not hold a secret. A submission that names `notify_seat` or `notify_sender`
but has no delivery command from `notify_command`, the environment or the settings still
runs, and its submit handle carries a `notify_warning` saying nothing will be
sent. By default an explicit sender is
checked against the submitting directory, as before. A deployment that wants
callers to attest from their run directories sets
`LIONAGI_MCP_SENDER_ROOTS` to an OS-path-separated list of absolute paths where
the server is declared; then a declared sender is checked against the run
directory the submission names in `cwd`, which must sit under one of those roots
and hold `.khive/config.toml`. A submission that names no `cwd` is checked
against the submitting directory, as before. The notice is delivered from the
directory that was checked, so the identity it claims is the one it is signed
with. The environment
variables `LIONAGI_MCP_NOTIFY_COMMAND`, `LIONAGI_MCP_NOTIFY_TARGET` and
`LIONAGI_MCP_NOTIFY_SENDER` set a process-wide default, and
`LIONAGI_MCP_NOTIFY_CWD` names the directory delivery runs in instead of the
checked (or submitting) one. These are the server operator's settings and are used as given:
the sender check applies only to a `notify_sender` passed on the submit. With no
sender from either, a delivery command that takes `{sender}` is not run, and one
that does not reports whatever identity it resolves from the directory it runs
in. Delivery outcome is recorded on the job and surfaced in
`job.status` (`notify_delivery`), so a notice that failed to send is visible
rather than silently lost. `job.list` carries the same outcome collapsed to one
word in `notify_delivery_state` — `delivered`, `delivered_unverified` when it
exited zero but that command shape's zero exit doesn't prove a send, `failed`
when the notifier reported its own failure, `unknown` when an attempt's final
result was interrupted or it was stopped for running past its deadline, or
`none` when no notifier was configured — so a run whose notice never went out
is spotted while scanning runs, not only when one is looked up. The full `job.status.notify_delivery`
object is null only for a non-terminal run.

When a running notifier times out, `job.status.notify_delivery.process_cleanup`
and the separate `job.list` field `process_cleanup` report the same observation.
`confirmed_empty` means the process group identified at launch was observed
empty after termination and before the cleanup deadline. `unconfirmed` means
that could not be established. An absent field means no observation was made.
The notice may have been delivered in either case. Its delivery state stays
`unknown` and cleanup never triggers a resend.

### Where a terminal callback comes from

`li doctor --notify-settings` names the settings files that supply
`notify.on_terminal` and how it resolves, without running it. It runs in place of
the ordinary `li doctor` checks. `--project-dir DIR` reads as a run started in
`DIR` would (default: the current directory), and `--json` prints the same report
as JSON. For each part of the value (the whole value when it is a string, otherwise
`enabled`, `adapter.kind`, `adapter.ref` and each element of a list such as
`adapter.argv`) it names the file that supplied it, so a list built from the global
and the project file shows which elements came from which. It also prints the
project file it found and where that file resolves when it is a link, the search
root in force, and how durable mode classifies the two files. It exits 0 whatever
it finds, and 1 when a settings file cannot be read or
`LIONAGI_PROJECT_SEARCH_ROOT` is invalid. Values are printed as the files hold
them, arguments included, so a notifier keeps a secret in its environment rather
than in its arguments.

The project file is the nearest `.lionagi/settings.yaml` at or above the run's
directory. A nearest entry that is not a readable file, a dangling link included,
is a read failure; the search does not pass over it to a farther file. With
`LIONAGI_PROJECT_SEARCH_ROOT` unset or empty, the search stops at the nearest
directory at or above the run's directory that holds a `.git` entry (a directory or
a file) or is the account home, so a submodule or a worktree is its own bound and a
settings file in its superproject is not read. A run outside every repository and
outside the account home reads only its own directory.
`LIONAGI_PROJECT_SEARCH_ROOT=/` is the explicit unbounded walk through every parent
directory. Any other value, an absolute path to an existing directory, stops the
search at that directory. A run whose directory, with its links resolved, is not
inside it has no project settings, and a settings file inside it that is a link
leading out of it is a read failure naming both paths. The bound applies to every
setting the project layer carries, and child processes inherit it. To run fully
apart from the account's settings, point `HOME`, `LIONAGI_HOME` and
`LIONAGI_PROJECT_SEARCH_ROOT` into one scratch directory. The search ends with no
project file when it reaches the account home's own `.lionagi` (the home the
password database names, not `HOME`) or the global settings file itself, each
compared as the same directory or file rather than by spelling, so in that mode
the global file is not read a second time as the project file.

### Spawning and the MCP server set

The four spawn verbs (`agent.submit`, `flow.submit`, `fanout.submit`,
`play.submit`) accept `exclude_mcp_servers`, a list of server names to remove
from the MCP config the submission resolves before its immutable snapshot is
written. Every name must exist in that config — a name it does not declare is
refused rather than silently ignored — and the parameter cannot be combined
with `mcp_config` or `no_mcp_config`, since neither leaves a resolved set to
filter. The removed names are reported as `excluded_mcp_servers` on the handle,
the job record, and `job.status`.

A run is write-capable when its `agent.submit` arguments or its agent profile
set `yolo` or `bypass`, or when it resumes or continues a branch, which reloads
the provider settings that branch kept. Every `flow.submit`, `fanout.submit` and
`play.submit` run is write-capable too, because it casts its workers onto
profiles while it runs. By default a write-capable run gets no separate khive
actor, and a submission without `cwd` is accepted as before.

To give writable runs an identity distinct from the submitter, set
`LIONAGI_MCP_CHILD_ACTOR_SUFFIX` on the `li mcp` server. With a nonempty suffix
and a `cwd`, the run gets `<submitting actor><suffix>`. Two runs with the same
submitter and suffix get **the same actor**, even in different directories.
The suffix is a server setting. It has no run ID substitution.

For a distinct actor per run, have the launcher reserve the **complete actor
name** for just that run before submission. Different submitters and suffixes
can produce the same name. For example, `a` with `:b:c` and `a:b` with `:c`
both give `a:b:c`. Check and reserve the name in one operation shared by all
submitters, excluding existing actors and names reserved for other runs.
Keep each name unique across runs. If the launcher cannot guarantee this,
stop before submitting. `li mcp` does no such reservation.

After reserving the names, start a separate server process for each submission
with its assigned suffix and give each run its own working directory. For
example, start the first process with
`LIONAGI_MCP_CHILD_ACTOR_SUFFIX=:run-001 li mcp` and the second with
`LIONAGI_MCP_CHILD_ACTOR_SUFFIX=:run-002 li mcp`. Submit one writable run to
each. Keep the same MCP server list. Check `child_actor` in each `job.status`
for the expected name. This checks the configured identity only. The submitter
must be named, the suffix must contain no whitespace or control characters,
and the submitting actor must not already end in that suffix.

Before launch the server writes the derived identity to `<cwd>/.khive/config.toml`.
The mint copies the submitting directory's
config and rewrites only its `[actor]` table; it refuses when the run has no
own directory, when the submitting directory has no actor config, or when the
run directory already holds a config other than exactly the one it would mint;
a config that is exactly that one is reused as it is, and one minted before the
submitting config changed is refused until it is removed. The server also
keeps a read-only copy of that config in the run's own job directory, and the
run's khive servers start on the copy with the actor pinned, so a child that
rewrites the config in its tree through a shell command does not change who its
later writes are signed as. A copy whose bytes no longer match the digest taken
at submit is not used, even when it still names the actor. `job.status` reports the result as `child_actor`,
`child_actor_config`, `child_actor_config_copy` and `submitting_actor`, and once
the run ends, `child_actor_config_check` says whether either file differs from
what was minted.

---

## `li handshake`

Report what this installation is, for a program deciding whether it can talk to
it. Pair it with `--machine`, since a program is the only caller this is for.

```bash
li handshake --machine
```

```json
{"ok": true, "contract_version": 1,
 "data": {"contract_version": 1, "min_supported_version": 1,
          "implementation": "lionagi", "implementation_version": "0.30.2",
          "module": "/path/to/lionhub/serve/cli"},
 "error": null}
```

`contract_version` is the machine-result contract this build speaks and
`min_supported_version` is the oldest it still accepts. A caller checks both
once at startup, then validates `contract_version` on every envelope afterwards
— the binary at a pinned path is replaced during normal operation, so a
handshake governs registration and never stands in for per-response checking.

`module` is where the code being served actually lives, which answers "is this
the checkout I think it is" without guessing from a version number.

---

## `li runs`

List the runs recorded on disk and what each one wrote.

```bash
li runs --machine [--limit N]
```

Each entry carries the run id, its state root, its artifact root, and the
artifacts found there. It reports which runs EXIST and what they left behind,
not whether any of them finished or succeeded — for that, ask `li job status` or
the MCP `request` operation `job.status`, which carry the terminal and outcome
derivations.

The artifact list is wrapped in the availability shape, so a directory that could
not be read is reported as unavailable with a reason rather than as a run that
produced nothing.

---

## `li lifecycle`

Report what the lifecycle store records about one CLI run.

```bash
li lifecycle <run-id> --machine
```

This is the one path from a run id to the rows the lifecycle writers actually
write. A normal teardown records an end; so does `li kill`, which writes the
row and signals the process without touching the MCP job record or the run
manifest. A caller holding only a run id and reading only those two would see a
dead process with no recorded end, which is what an orphaned run looks like.

The answer is read-only and carries its own availability. An established answer
with `found: false` means no session was ever recorded under this id. An
unavailable one means the store could not be read at all, which is not a
statement about the run. A caller that collapsed the two would report a run as
finished, or as never started, on the strength of a database it never opened.

The store consulted is the one `LIONAGI_STATE_DB_URL` names when it is set, and
the default otherwise — including for the question of whether a store exists at
all, so a configured store is never reported missing because the default path
is absent.

---

## `li state migrate`

```bash
li state migrate
```

Upgrade the configured SQLite or PostgreSQL state store and print its committed
schema version. The command uses `LIONAGI_STATE_DB_URL` when configured and the
default local `state.db` otherwise. Run it for a recognized older store or a
current-version store with incomplete historical session end-time repair.
Stop writers and close all handles before migrating an existing store.
See the [state store upgrade note](internals/state-db.md#upgrading-an-existing-store)
for the cutover and the automatic migration setting.

## Machine mode: `--machine`

Any command that reaches the dispatcher accepts `--machine`, which turns its
output into exactly one JSON object on stdout:

```json
{"ok": true, "contract_version": 1, "data": {...}, "error": null}
```

Exactly one of `data` and `error` is present, and `error.kind` is a closed set a
caller may branch on. Diagnostics, progress and warnings go to stderr, so stdout
carries the object and nothing else — a caller can parse it without scanning for
where the JSON starts.

Anything derived from a read that can fail is wrapped rather than flattened:

```json
{"available": false, "value": null, "reason_code": "unreadable",
 "detail": "permission denied"}
```

This keeps "there are no artifacts" and "the artifacts directory could not be
read" from sharing an encoding, which is the difference between a caller
reporting an empty result and reporting a broken one.

Check the exit status before parsing. **78 means nothing executed** — the
environment could not run the work at all — and stdout on it is never read as a
result of the submitted work, because attributing an environment fault to the
submitted work is the misattribution the code exists to prevent.

For `--machine` before the first `--`, the CLI makes a best-effort attempt to emit an
`unavailable` envelope on exit 78. What stdout can hold on exit 78, in either mode, and
what a consumer accepts there are stated in
[ADR-0106 D8](adr/ADR-0106-lion-machine-result-contract-v1.md#d8-a-valid-envelope-is-authoritative-the-exit-status-answers-at-the-transport-level).

The full contract, including how `status`, `terminal` and `outcome` divide the
question of whether a run is over, is in
[ADR-0106](adr/ADR-0106-lion-machine-result-contract-v1.md).

---

## `li engine run`

Run a domain-specific multi-agent engine pipeline without writing Python. Progress
events stream to stderr; the final result is emitted as JSON on stdout for piping.
Run records persist in the StateDB `engine_runs` table. Source: `cli/engine.py`.
Provider workers belong to the engine's persisted signal-session row; a supplied
`--session-id` remains a parent association. Owned worker work drains before the
engine/session is terminalized and its database closes.

The command exits 1 and records the run `failed` when every sub-agent fails, and
when the run degrades (budget or deadline) without producing any result text. A
degraded run that still produced text is recorded `completed` and exits 0, with
the degradation in its JSON and outcome.

```bash
li engine run research 'What are the latest advances in GQA?'
li engine run review   'See artifact.py' --model claude/sonnet
li engine run coding   'Implement a BFS traversal' --test-cmd 'pytest'
li engine run hypothesis 'Finding: X causes Y' --export-dir ./out
li engine run planning 'Build a REST API'
```

| Arg/Flag | Default | Notes |
|----------|---------|-------|
| `kind` | — | Engine kind (e.g. `research`, `review`, `coding`, `hypothesis`, `planning`) |
| `spec` | — | Main input: topic / artifact / spec / findings / prompt |
| `--test-cmd CMD` | none | Validation command; required for the `coding` kind |
| `--export-dir DIR` | none | Output directory (`coding`, `hypothesis`) |
| `--model MODEL` | default | Provider/model override |
| `--max-depth N` | kind default | Max recursion/expansion depth |
| `--max-agents N` | none | Cap on spawned sub-agents |
| `--session-id ID` | none | Associate with an existing StateDB session |
| `--no-persist` | false | Skip writing the run record to StateDB |

---

## Agent profile layout

A profile is resolved by name. Two layouts are supported:

```text
~/.lionagi/agents/
    orchestrator/                      # preferred — directory layout
        orchestrator.md                # main profile
        patterns/                      # optional supplementary references
            empaco.md
        refs/
            commit-conventions.md
    legacy.md                          # flat layout — backward compat
```

`li agent -a NAME` and `li o flow -a NAME` check for
`<NAME>/<NAME>.md` first and fall back to `<NAME>.md`. Supplementary files
beside the main profile are **not** injected into the initial system prompt
— the agent reads them on demand (via direct file reads or `li skill`).

Project-local `.lionagi/agents/` takes precedence over `~/.lionagi/agents/`.

See the [agent examples](https://github.com/ohdearquant/lionagi/tree/main/examples/agents)
for `minimal/` and `with-refs/`
templates.

### Profile format

A profile is YAML frontmatter followed by a markdown body (the system prompt).
Source: `cli/_agents.py` (`AgentProfile`).

```markdown
---
model: claude_code/opus
effort: high
yolo: true
---

You are an implementer. Write production code, not stubs...
```

All frontmatter fields are optional; matching CLI flags override them at invocation, except that
`mcp: none` cannot be combined with `--mcp-config`.

| Field | Notes |
|-------|-------|
| `model` | Provider/model spec (e.g. `claude_code/opus`, `codex/gpt-5.4-xhigh`) |
| `effort` | Reasoning effort level (e.g. `high`, `xhigh`) |
| `yolo` | Auto-approve tool calls. For Codex, `yolo: true` enables sandboxed file access. |
| `fast_mode` | Route via the OpenAI priority tier (codex only) |
| `mcp` | Set to `none` to start without MCP servers. See [Profile MCP selection](#profile-mcp-selection). |
| `contain_account_integrations` | Codex only. `true` turns the signed-in account's `apps` and `plugins` features off for this role (`--disable apps --disable plugins`); `false` leaves them as the account and config set them. A codex launch that is not contained fetches the plugin catalog into its codex home at startup (measured on codex-cli 0.162.1). When the key is omitted, a codex launch is contained unless the profile names `account_connectors`, and a launch with no profile, or a bare worker, is contained. Contained by default: `li agent` new runs and resumes, orchestration planners and workers, and branches cloned from the orchestrator (spawned nodes, fanout synthesis, retried nodes). Opt-in only, until #4267 changes their default: `AgentSpec` / `create_agent`, `OrchestrationEngine`, and a codex request built directly, which take `contain_account_integrations=True`. A branch cloned from the orchestrator does not carry its `account_connectors`; it is contained unless the orchestrator opted out with `false` and named no connectors, in which case the clone keeps that opt-out. A codex profile's resolved view in the agent roster reports the containment it gets, including when the key is omitted |
| `account_connectors` | Codex only. List of the account's app connectors the role is for. Naming any leaves both features as the account and config set them, even when contained. Never written into run records or branch snapshots |
| `contain_user_settings` | Isolate Claude flow and fanout workers from user, project and local settings. Default `false`. See [Claude worker setting containment](#claude-worker-setting-containment). |
| `tools` | Claude Code only. List of the built-in tools the agent has at all, for example `[Read, Grep, Glob]`; it becomes `--tools`. Each entry is a non-empty string and the list must name at least one tool: an empty list is refused rather than read as "no tools" or "no restriction". The one other value is the word `none`, written with no list around it (`tools: none`): the agent has no built-in tool at all (`--tools ""`) and works only through the MCP servers it is handed, so a role that also names its servers with `--mcp-config` reads, writes and runs commands nowhere but through them. A list that names `none` as a tool is refused. Leave the field out to keep every built-in tool |
| `allowed_tools` | Claude Code only. List of tools (or tool patterns such as `Bash(git status:*)`) the agent may use without asking; it becomes `--allowedTools`. Each entry is a non-empty string |
| `disallowed_tools` | Claude Code only. List of tools the agent may not use; it becomes `--disallowedTools`. Each entry is a non-empty string. A `light` workload adds `Edit`, `Write` and `NotebookEdit` to this list |
| `no_access` | gemini-cli only. `true` denies the agent and its subagents every file and command tool; web search, subagents, swarm and timers still answer, and MCP tools are not shown to be denied (see `--no-access`). Refused on any other model, with `yolo` or `bypass`, and in a flow, fan-out, play or engine. `--no-access` sets it for one run. A value other than `true` or `false` warns and reads as `true` |
| `timeout` | Default hard timeout in seconds. `--timeout` (or the `timeout` a caller passes) wins over it. The run records the deadline it is held to as `deadline` in its `run.json`, with `seconds` and `origin` (`explicit` or `profile`), plus `legs` (the first attempt's share and the continuation's) when `resume_on_timeout` splits it, which `job.status` returns under `run`; a run past it ends as `timed_out` |
| `idle_timeout` | Seconds of silence from an answering worker before the run counts as stalled; defaults to `LIONAGI_WORKER_IDLE_TIMEOUT` (`600`). `--idle-timeout` overrides it |
| `workload` | `light` or `heavy` (default). Sets how the role's CLI workers count against the agent caps and how they are confined; see [Agent caps and workload](#agent-caps-and-workload). Any other value reads as `heavy` with a warning. `--workload` overrides it, and orchestration workers take their own profile's value. A flow graph node at `light` also confines its worker light; one at `heavy` changes only how the worker counts against the caps |
| `scratch` | `true` or `keep` gives each `li agent` run of the role a writable directory of its own, `scratch` in the run's state directory; see [Scratch directory](#scratch-directory). `false` or no key gives none, and any other value refuses the profile |
| `resume_on_timeout` | Set to `once` for one automatic continuation inside the run's deadline; see [`li agent`](#li-agent) for how the deadline is split |
| `lion_system` | Prepend `LION_SYSTEM_MESSAGE` to the body (default: `true`) |
| `artifact_defaults` | Expected-artifact defaults; see [ADR-0064](adr/ADR-0064-cli-execution-outcome-and-completion-record.md) |

`tools`, `allowed_tools` and `disallowed_tools` are checked when an agent launches. A value that is
not a list of non-empty strings (or, for `tools`, the word `none`) is refused with the field named, and so is a role that declares
any of them while the agent's model runs on another provider, with the field and the provider
named: a field that would be ignored is an error. On `li agent -r`, a field the role declares
replaces the stored one and a field it leaves out keeps the stored value. In `li o flow` and
`li o fanout` the orchestrator and each worker take their own profile's fields; a bare worker
has no profile. An agent a worker spawns takes the fields of the role it names. One that names
no role is a copy of the orchestrator's branch, and the orchestrator profile's fields confine
the orchestrator's own process only, so the copy does not carry them: it runs as a worker with
no role does, with the contained tools and the run's servers when the worker that asked for it
is run with `contain_user_settings`, and with none of the three fields otherwise. The denials
of a `light` workload do not depend on these fields: the copy counts against the caps with the
workload of the worker that asked for it and is confined as that worker is.

#### Claude worker setting containment

Claude only, for this role's workers in `li o flow` and `li o fanout`, and for every Claude
agent such a worker spawns, whatever role it names: a codex one runs with
`--ignore-user-config`, as every codex worker does, under its own role's sandbox and approval
settings, and a spawn on any other CLI is refused.

`true` has the CLI load no settings files for the worker (`--setting-sources ""`): your user,
project and local settings do not apply to it, so **your own hooks, PreToolUse guards included,
and your permission rules stop gating that worker**, and its plugins, subagent definitions and
slash commands are gone too. The files stay on disk, where the worker's own Read and Bash tools
can still open them. In their place the worker gets the built-in tools Read, Glob, Grep, Edit,
Write, Bash, WebFetch and WebSearch and only the MCP servers the run hands it, none when the run
resolves no set, runs those without asking (`--permission-mode dontAsk`, which also replaces
`yolo`), and cannot start Agent or Task subagents.

The role's tool fields can narrow that and never widen it: its `tools` replace the list of eight
and must all lie within it, and `tools: none` leaves the worker no built-in tool, only the
servers' tools; its `allowed_tools` may name only those tools or the tools of the servers the
run hands the worker (`mcp__<name>` or `mcp__<name>__...`), each entry as one rule, which is a
tool name with no whitespace, comma or parenthesis, optionally followed by one parenthesised
argument pattern that closes at the end of the entry (`Bash(git status:*)` is judged by `Bash`);
its `disallowed_tools` are denied beside Agent and Task. Anything else is refused when the
worker is built, naming the tool or entry, the role and the contained set, and the worker is
granted only the tools it has. An agent such a worker spawns with no role named takes none of
the orchestrator profile's tool fields (see below), so it gets the eight tools and the run's
servers.

The flag is read from the block's top-level keys as YAML parses them, its key matched as
written, so a key nested under another setting, or spelled in another letter case or with
dashes, is not the flag, and when no top-level key sets the flag such a key warns that it does
not: an indented block, a quoted or `?` key and a `<<` merge key all count, an explicit key wins
over a merged one, and a key given more than once, of which YAML keeps the last, warns and
leaves the flag off only when every one reads `false`.

A value other than `true` or `false` warns and contains: an empty one, `null`, `0` and the YAML
1.1 words `off`, `no`, `yes` and `on` included.

An unreadable leading frontmatter block that names `model` or `effort` anywhere causes refusal,
as does one that names `tools`, `deny_read`, `read_roots`, `read_only` or `no_access`. This keeps
the worker from running on default model and effort, or with reads, writes or tools its profile
limits, after losing those declarations.

An unreadable profile that can continue warns that every setting in its frontmatter is ignored.
It contains when the block names `contain_user_settings` anywhere. A block with no closing
`---` runs to the end of the file. A block with no settings in it, empty or comments only,
neither warns nor contains, even when a comment names the flag.

A byte-order mark or another invisible format character ahead of the frontmatter does not hide
it. Any other character on the delimiter's line hides the block and every setting in it. A line
in the hidden block setting `model` or `effort` as a key causes refusal, as does a line setting
`tools`, `deny_read`, `read_roots`, `read_only` or `no_access`. A profile that can continue warns when its hidden block reads as
settings, names the flag, or does not read and ends at a closing `---`. Such a block contains
when it sets the flag, whatever value it gives, or names it
anywhere while reading as a list or a line of text or not reading at all, as a frontmatter that
does not read does: a block that opens the profile was written as its frontmatter and none of
its settings apply, so the worker is contained rather than run on your settings, and your own
hooks and permission rules do not gate it until the profile is fixed.

Text on lines of its own ahead of the first line that is exactly `---` leaves the profile all
prompt, as before, and no block after it applies, the flag included. So that a containment
request is never lost in silence, a profile is refused, naming the block's line and asking for
the block to be moved to the top of the file, when any block after that text, closed or not, has
a line setting the flag as a key, reads as settings that set it, or does not read and names it.
A line in such a block setting `model` or `effort` as a key also causes refusal, since these
settings would have no effect. Every span between two lines of three or more dashes counts as
a block there, including the block after a closing line. A rule in the prompt cannot hide a
declaration. An unclosed block runs to the end. Lines inside code fences are examples and stay
prompt.

Containment is unchanged for `li agent -a`, which prints the same profile warnings. Default
`false`

#### Profile MCP selection

Set `mcp: none` at the top level of a profile to launch its agent or worker with no MCP servers.
This has the same effect as `--no-mcp-config`. An explicit `--mcp-config` conflicts with the
profile and is refused before that agent starts. Any profile value other than `none` is refused.
A nested `mcp` key without a top-level declaration is refused: it would leave the choice unset.

A resumed branch keeps its recorded profile choice and refuses `--mcp-config`, even if the
caller omits the profile on resume. A resumed flow keeps its orchestrator's recorded choice.
The planner runs with the orchestrator's profile and its MCP containment. Each planned worker
uses its own profile.

#### Scratch directory

A role whose sandbox is otherwise read-only, a reviewer for one, still needs somewhere to write
while it runs the project's tests. `scratch: true` gives each `li agent` run of the role a
directory, `scratch` inside the run's state directory, made with mode 0700 before the first turn
and removed when the run ends. `scratch: keep` leaves it in place for you to read. The directory
is the one place the child's sandbox may write beyond what the role already grants, and the
child's `TMPDIR`, `TMP` and `TEMP` name it. run.json records it under `scratch`: its `path` and
`keep`, and at the end whether it was `removed` and any `removal_error`.

Removal goes by the recorded path and touches nothing else. A symbolic link inside is removed as
a link and what it points to is left alone. When the directory itself has become a symbolic link,
is no longer a directory, or is not where it was made, it is left exactly as it is and
`removal_error` says why. A directory left read-only inside, a module cache for one, is opened up
to its owner without following a link and removed. What could not be removed is named there too:
a file a process the child left running is still writing, what is inside a directory its owner
cannot open for reading, or, before Python 3.13, a tree deeper than the open-file limit.

A direct `li agent` run on a Claude Code or codex model gets a scratch directory, and that covers
`agent.submit`, agent schedules and a leg host's launches, which start `li agent`. For a codex
model the directory is one more write entry in the child's permission profile, a read-only one
included, and the commands the child runs get `TMPDIR`, `TMP` and `TEMP` naming it. A codex run
is refused before its run directory is made under `bypass_approvals`, which turns codex's sandbox
off, and with the child sandbox switched off. It is refused when its command line is built for a
scratch path that is, holds or lies inside a denied location or the sandbox probe record
directory, for one inside a `/tmp` or `$TMPDIR` its permission profile makes read-only, and on a
probe record whose `scratch_env` arm did not pass. Each other run refuses the profile before its
run directory is made, naming the reason: a Gemini CLI model, an API model, and the orchestrator's
role in `li o flow`, `li o fanout` and `li play`. A worker's role in a flow, fan-out or play is
refused when the worker is resolved, after the orchestrator's run directory exists. Remove
`scratch` from a profile to use it there.

The handling of a hard link from the scratch directory to a file outside the writable roots has
not been measured, by Claude Code's sandbox or by codex's, as it has not been for the working
directory.

macOS limits a unix socket path to 104 bytes. A tool that makes a socket under `TMPDIR` can pass
that limit when the run directory is deep; a shorter `LIONAGI_HOME` shortens every run's path.

When `lion_system: true`, the global Lion system preamble is prepended to the body
to form the system prompt. Set it to `false` for a verbatim body (e.g. when the
profile already carries its own complete system prompt).

---

## Run-ID and persistence

Task-producing `agent`, fan-out, flow, and playbook invocations allocate a run
directory. Administrative commands such as `doctor` and `monitor` do not. Run
IDs use the format `YYYYMMDDTHHMMSS-{6hex}`. Source: `lionhub/src/lionhub/orchestration/runs.py`.

```text
~/.lionagi/runs/{run_id}/
  run.json                        manifest (command, branches, artifact_root)
  branches/{branch_id}.json       branch snapshot — resumable via -r / -c
  stream/{branch_id}.buffer.jsonl live chunk buffer during streaming
  artifacts/                      deliverables — only when --save was NOT given
```

Authoritative state always lives under `~/.lionagi/runs/{run_id}/`, so any branch is
resumable from anywhere. User-facing artifacts (per-agent working dirs, `synthesis.md`,
`flow.log`, `flow_dag.png`) land in the `--save` directory when one is provided,
otherwise in `artifacts/` under the run dir. The `--save` directory is **not**
authoritative state — deleting it does not break `-r`.

Pre-run-scoped sessions (legacy `~/.lionagi/logs/agents/{provider}/{branch_id}`) are
still read as a fallback on resume.

Resume any prior branch:

```bash
li agent -r 20260420T110143-a1b2c3 "follow up"
li agent -c "continue most recent"
```

### Env Vars

| Variable | Purpose | Source |
|----------|---------|--------|
| `LIONAGI_RUN_ID` | When explicitly set for a task-producing child process, reuse the supplied run ID | `lionhub/src/lionhub/orchestration/runs.py` |
| `LIONAGI_HOME` | Override `~/.lionagi/` base dir | `lionagi/utils.py` |
| `LIONAGI_PROJECT_SEARCH_ROOT` | Stops the project-settings search at this directory (an absolute path to an existing directory); `/` lets it reach every parent. Unset or empty, the search stops at the nearest directory holding `.git` or the account home, whichever is nearer, and outside both reads only the run's directory. See [Where a terminal callback comes from](#where-a-terminal-callback-comes-from) | `lionagi/_settings.py` |
| `LIONAGI_WORKER_LIVENESS_TIMEOUT` | Seconds `run()` waits for a CLI worker's first stream chunk before retrying once, then raising `WorkerLivenessError`; default `120`, `0` disables. Applied by default only to endpoints that stream output early (`claude_code`, `codex`) — buffered endpoints (`gemini-cli`, `pi`) are unaffected unless `liveness_timeout` is passed explicitly to `run()` | `lionagi/operations/run/run.py` |
| `LIONAGI_WORKER_IDLE_TIMEOUT` | Maximum silence between chunks from an early-streaming CLI worker; resets per chunk, defaults to `600`, and `0` disables. A miss after partial output raises `WorkerLivenessError` (`worker.stream_idle`) without retry. Buffered endpoints are unaffected unless `idle_timeout` is passed explicitly to `run()` | `lionagi/operations/run/run.py` |
| `LIONAGI_MAX_SUBAGENTS`, `LIONAGI_MAX_SUBAGENTS_HEAVY`, `LIONAGI_MAX_SUBAGENTS_<ENGINE>` | Machine-wide caps on CLI workers; unset or `0` means no cap. See [Agent caps and workload](#agent-caps-and-workload) | `lionhub/src/lionhub/providers/_subagent_admission.py` |
| `LIONAGI_SUBAGENT_ADMIT_WAIT_SECONDS` | How long a CLI worker waits for a slot before it is refused; default `600`, `0` refuses at once | `lionhub/src/lionhub/providers/_subagent_admission.py` |
| `OPENAI_API_KEY` | OpenAI REST API key (for `iModel`, not for `codex` CLI alias) | `lionagi/config.py` |
| `ANTHROPIC_API_KEY` | Anthropic REST API key (for `iModel`; `claude` alias uses `claude login` instead) | `lionagi/config.py` |
| `GEMINI_API_KEY` | Gemini API key (`gemini` provider, not `gemini-code` CLI auth) | `lionagi/config.py` |
| `GROQ_API_KEY` | Groq key | `lionagi/config.py` |

---

*Sources: `cli/agent.py` · `cli/team.py` · `cli/orchestrate/__init__.py` · `cli/orchestrate/fanout.py` · `cli/orchestrate/flow.py` · `lionhub/src/lionhub/orchestration/spawn.py` · `lionhub/src/lionhub/orchestration/runs.py`*

Next: [Python API reference](api/index.md)
