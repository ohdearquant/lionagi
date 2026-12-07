# ADR-0133: Machine-wide admission for CLI agents

- **Status**: Proposed
- **Kind**: Aspirational
- **Implementation-status**: implemented — D1-D7
- **Area**: service-providers
- **Date**: 2026-10-18
- **Relations**: extends ADR-0030 D4 (one subprocess entry point for agentic providers); read with
  ADR-0029 (per-model request admission, a different layer) and ADR-0106 D8 (exit statuses)

## Context

A CLI agent is a process tree, not a request. `codex`, `claude`, `agy` and `pi` each start a
runtime, and most start their own MCP servers and tool subprocesses beneath it. A machine that
runs agents from several places at once (a fan-out of reviewers, a flow's workers, scheduled
legs, someone's own `li agent`) starts as many of these trees as the callers ask for, and nothing
in lionagi counts them across processes.

**P1 — no cap spans processes.** Every limit lionagi had on concurrent work lived inside one
process: a flow's `max_concurrent`, a fan-out's worker count, an `iModel`'s rate-limited processor
(ADR-0029). Ten `li` processes each within their own limit can start ten times that many agents,
and the machine pays for all of them. When memory runs out, the kernel does not refuse the next
agent; it slows or kills whatever is running, including work that was nearly done.

**P2 — every engine spawns through one function, and nothing sits there.** Since ADR-0030 D4,
every agentic CLI provider starts its child through `ndjson_from_cli()` in
`lionagi/providers/_cli_subprocess.py`. It is the one point every CLI agent passes, whatever
started it, and the right place for a count; until now it admitted every call.

**P3 — "read-only" agents cost the same and were treated the same.** A reviewer that only reads
and a builder that compiles both hold a full agent tree, but they do not need the same budget:
the expensive part of a builder is what it runs (compilers, test suites), and a reader that is
confined to its working directory cannot start those on the rest of the machine. Without a class
there was no way to give readers more room than builders, and no enforced meaning to "this agent
only reads".

**P4 — a refusal had no shape.** A caller that wanted to hold an agent back had nothing to raise
that a launcher could tell from the agent's own failure, so a capped spawn would read as a failed
run.

**P5 — nothing bounded how deep agents start agents.** A CLI agent can run `li agent` itself,
through a shell tool or through an MCP server it was given, and the agent that starts can do the
same. Each level holds its slots while it waits on the next, so under a cap a nested agent waits
for a slot its own ancestor holds until it is refused, and without one nothing stops the chain.

| Concern | Decision |
|---------|----------|
| Where the count happens | D1: one admission call in `ndjson_from_cli()` before the child starts |
| What is counted, and against what | D2: pools `all`, `heavy` and one per engine, capped by environment variables; unset or `0` means no cap |
| Who holds a slot, and when it frees | D3: an `flock` held by the spawning process on a per-slot file, plus a record naming the child |
| What happens at the cap | D4: wait up to 600 s by default, then refuse with `SubagentAdmissionRefusedError`; `li agent` exits 75 |
| What `light` means per engine | D5: confinement the engine can enforce, or a refusal where it can enforce none |
| How a person sees it | D6: `li monitor` prints held slots per pool; machine mode carries the same data |
| Agents inside agents | D7: an agent lionagi started cannot start another through lionagi; refused at once, exit 1 |

Out of scope:

- **API-model agents.** An API model leg is a request, not a process tree; its concurrency is the
  request-admission policy of ADR-0029. Admission here applies only where a CLI child starts.
- **Memory or CPU measurement.** A cap is a count. Whether the host has room is a different
  question with a different instrument, and admission does not read the host's memory.
- **Scheduling order between waiting agents.** Waiters retry independently; there is no queue
  and no priority (Alternatives).
- **Network filesystems.** Slot files live under `LIONAGI_HOME`; `flock` on a network filesystem is
  not a cross-host lock, and a cap is per machine.

## Decision

### D1 — One admission call at the single spawn site

`ndjson_from_cli()` takes a lease before it starts the child and holds it until the child's
process group has ended:

```python
async def ndjson_from_cli(
    cmd: list[str],
    *,
    ...,
    engine: str | None = None,
    workload: str = DEFAULT_WORKLOAD,   # "heavy"
) -> AsyncIterator[dict]: ...

# lionagi/providers/_subagent_admission.py
async def admit_subagent(
    *,
    engine: str | None,
    workload: str = DEFAULT_WORKLOAD,
    environ: Mapping[str, str] | None = None,
) -> SubagentLease: ...

@dataclass
class SubagentLease:
    slots: list[_Slot]
    def record_child(self, pid: int, create_time: float | None) -> None: ...
    def release(self) -> None: ...
```

Each provider passes its engine name: `codex`, `claude`, `gemini`, `pi`.

**Exact semantics.**

- With no pool capped, `admit_subagent()` returns an empty lease and touches no file. An
  uncapped install behaves as it did before this ADR.
- The nested-agent check (D7) runs before admission, and the stdin payload is encoded before it,
  so neither a nested agent nor an input that cannot be encoded waits for or holds a slot.
- The lease is taken before `create_subprocess_exec`, so an agent refused for a full pool has no
  child. Two refusals come after the child has started. A child whose start time cannot be read
  and that is still running is killed before the refusal is raised (D3); any process it started
  by then is not signalled: with no start time, nothing shows that its process group is still the
  child's. A child that has already exited and been collected is not refused by the admission
  (D3, the bullet on a child that has already exited).
- After the spawn, `record_child(pid, create_time)` writes the child's identity into every slot.
  A slot it cannot write is the second refusal, `SubagentAdmissionRefusedError` naming the pool:
  that slot would read free once its holder exited while the child ran, so ending the child's
  process group is attempted and the slots are released before the error reaches the caller. A
  slot written only in part is refused the same way: what the file then holds may not parse,
  may parse to a record naming another child or this child with another start time, or may by
  chance parse to this child with its exact start time. Only the last keeps the slot held for
  this child once its holder exits, so every short write is refused. If ending the group raises
  after either refusal, the slots keep their locks until this process exits, since not every
  slot then holds the child's whole record with its start time.
- The lease is released when the spawn raises, when the `on_spawn` observer raises, and in the
  generator's final `finally` after `end_child_group()`, so a slot frees only once the group has
  been ended. Ended here means `end_child_group()` has returned: it signals the group, sends
  SIGKILL once the grace period (5 s) passes with members left, and waits that long again for the
  child, then returns whether or not every member has gone, so a member that survives SIGKILL can
  outlive its slot. If `end_child_group()` raises instead, nothing shows that the group has
  ended. When every slot holds the child's whole record with its start time, each gives up its
  lock and keeps that record, so it reads held while that child runs and free once it has gone,
  as after its holder exits. When any slot lacks that record, every slot keeps its lock until
  this process exits: the slots are kept or given up together.
- A cancellation that lands while the spawn is in flight unwinds the caller before the child
  arrives, and the slots stay held. When the creation call returns, the abandoned-spawn callback
  (ADR-0030 D4) records the child in its slots, sends SIGKILL to the child's group (to the child
  alone when the spawn-time witnesses do not prove the group is its) and then releases them; if
  that end raises, they are kept for the child in the same way. If the spawn task is itself
  cancelled, no pid reaches this process: asyncio closes the transport, which ends the direct
  child but not its group, and the slots are released then.

**Why this way.** The spawn site is the only point every CLI agent passes: `li agent`, flow and
fan-out workers, schedules and direct library use all reach it, and none of them has to opt in. A
cap placed in any one launcher covers only that launcher's agents (P1).

### D2 — Pools, caps and their variables

| Pool | Counts | Variable |
|------|--------|----------|
| `all` | every CLI agent | `LIONAGI_MAX_SUBAGENTS` |
| `heavy` | agents whose workload is `heavy` | `LIONAGI_MAX_SUBAGENTS_HEAVY` |
| `<engine>` | one engine's agents | `LIONAGI_MAX_SUBAGENTS_<ENGINE>`, e.g. `LIONAGI_MAX_SUBAGENTS_CODEX` |

**Exact semantics.**

- Variables are read from the admitting process's environment at every admission, so a change
  applies to the next agent without a restart. A pool stays full at the smallest cap its holders
  read (D3), so a raised cap admits past the agents admitted under the lower one only as they
  release; a lowered cap applies at once.
- Unset, empty or `0` means the pool has no cap.
- A value that does not parse as a whole number (`thirty`, `-1`, `2.5`) refuses the agent. A
  misspelled cap must not let agents start uncounted on a machine whose owner believes it is
  capped.
- An agent takes a slot in each capped pool it counts against, or in none (D3). It locks the
  pools in one order, sorted by pool name, so two admissions never each hold a lock the other is
  waiting for. A `light` agent never touches `heavy`.

**Why this way.** The total cap is the machine's budget. The heavy cap is narrower because heavy
agents are the ones whose own work (builds, test runs) competes for the machine. An engine cap
exists because engines differ: one engine's account may allow fewer concurrent sessions than the
machine does.

### D3 — A slot is a lock held by the spawning process, with the child named in it

A slot is the file `$LIONAGI_HOME/leases/subagents/<pool>/<index>.lock`, `index` in
`0..cap-1`, held with `flock(LOCK_EX | LOCK_NB)`. The directory is created `0700` and the file
`0600`. The holder writes a record into the file:

```json
{"cap": 4, "child_pid": 48211, "child_started": 1792345678.21, "engine": "codex",
 "holder_pid": 48190, "since": 1792345677.95, "workload": "light"}
```

`child_pid` and `child_started` are `null` until `record_child()` runs.

**Exact semantics.**

- **The lock belongs to the lionagi process, never to the child.** The descriptor is opened
  `O_CLOEXEC`, so the child and anything it spawns inherit nothing. A grandchild that daemonizes
  cannot keep a slot, and the kernel drops the lock when the holder exits, however it exits.
- **A recorded child that is still running keeps its slot.** The holder can die while its
  child, which leads its own session, keeps running. A free lock whose record names a child that
  is still the same process (pid and start time, through `lionagi.ln._proc`) counts as held. An
  unreadable process table counts as running, so a slot is never handed out on a probe that
  could not look. A child whose start time cannot be read never holds a slot by its record: its
  pid alone could name a process that took the pid over, so a record without a start time reads
  free once its holder exits, even while the child still runs. The spawn observes the child once more for its start time; if
  the second read has none too, the child is still running, and the admission holds at least one slot, the spawn is refused
  with the same `SubagentAdmissionRefusedError` a full pool raises, the child is killed, and the
  slots are released. The processes the child has started by then are left running: signalling
  its process group needs the start-time evidence that is missing here, as when the first
  observation fails outright. So a slot that has given up its lock is held only for a child
  recorded with its start time. With no cap set there are no slots to keep, and the child runs whether or
  not its start time can be read.
- **A child that has already exited is reported, never refused.** When neither observation reads
  a start time because the child has already exited and the spawn has collected it, so its exit
  status is known, the spawn is not refused: its slots are released and the caller receives the
  child's own exit status and output, as for any child that ran to its end. A start time is needed
  only to keep a slot for a child that outlives its holder, and a collected child holds nothing.
  The cost: a process the child started before it exited has no group identity on record, so it is
  neither signalled nor counted against any cap. This decision already accepts that exposure for
  the processes a refused child started. A child that is still running and whose start time
  cannot be read is refused and killed as stated above. This rule is the admission's alone: a
  spawn that also writes a worker record for its run still refuses a child whose start time
  cannot be read, whether or not the child has exited, because that record (ADR-0104 Decision 1)
  carries the start time observed at spawn.
- **Counting and taking happen under the pool's admission lock.** Each pool has an admission lock,
  `<pool>/.admission`. An admission takes the admission locks of all its pools before it counts
  any, counts every held slot at every index on disk, and takes a slot in each pool only once all
  of them have room; a slot taken before a later pool turns out full goes back. It is admitted to
  every pool or to none, never reads another admission's half-taken slots, and holds no slot in
  one pool while it waits on another. The admission locks are released before any wait.
- **A pool is full at the smallest cap in play.** Each record carries the cap its holder read. Two
  processes can read different caps from their environments, so a pool is full when its held
  slots reach the smallest of the admission's own cap and every cap its holders recorded: a
  process reading a cap of 3 cannot run a pool past a holder that read 2.
- **Release clears the record before unlocking**, so a released slot never names a child.
- **A lock with no record is a holder between those two steps.** It counts as held, and a pool
  that is full only because of one is re-read within milliseconds, up to 25 times, before any
  wait; a slot counted free and found locked when taken is treated the same. Without this an
  admission with a wait of 0 could be refused for a slot that was freeing that instant.
- **A record that cannot be read is no record.** A file over 64 KiB, nested past the JSON
  parser's depth, holding anything but a JSON object, or failing to read reads as no record, as
  the empty file a release leaves does. A free slot with such a record is free even when the
  child it names still runs: the process-table rule above is about a probe that could not look,
  and holding the slot on a record nobody can read would keep it taken until the file was
  deleted by hand. A locked slot with one still counts, as a lock with no record, but no cap is
  read from it, so that holder's cap no longer lowers the pool's limit.
- A pool directory that cannot be created or written refuses the agent.
- On a platform without `flock` (Windows) an uncapped agent runs as before and a configured cap
  refuses, because nothing could hold the slot it would count.

**Why this way.** A per-slot `flock` gets crash release from the kernel: no reaper, no stale pid
to recycle, no daemon that has to be alive for a cap to hold. The record is what makes a slot
outlive its holder when the child survives it, which a bare lock cannot do.

### D4 — Waiting, refusal and its exit status

When a pool is full the admission retries every two seconds, jittered by ±25%, until
`LIONAGI_SUBAGENT_ADMIT_WAIT_SECONDS` (default `600`; `0` refuses at once) runs out, then raises:

```python
class SubagentAdmissionRefusedError(ProviderError):   # lionagi/providers/_provider_errors.py
    retryable: ClassVar[bool] = True
    pool: str
    cap: int
    holders: tuple[int | None, ...]
```

with one line of text, for example:

```text
subagent admission refused: heavy codex agent waited 600s; pool 'heavy' is at its cap of 6
(LIONAGI_MAX_SUBAGENTS_HEAVY), held by pid 48190 (child 48211), 48302 (child 48317), ...
```

**Exact semantics.**

- A wait that does not parse as a non-negative finite number refuses.
- The refusal is a `ProviderError` with `retryable = True`: the same request admits once a slot
  frees, or once the cap rises and the holders that read the lower cap have released (D3).
- `iModel.stream()` re-raises a stream failure as a `ValueError` caused by the provider's error.
  `li agent` walks that cause chain: a refusal anywhere in it prints the refusal itself, not the
  wrapper, and the command exits **75** (`EX_TEMPFAIL`, `EXIT_CODE_SUBAGENT_REFUSED` in
  `lionagi/cli/_util.py`).
- The run row records the failure as a retryable provider failure naming
  `SubagentAdmissionRefusedError` (`lionagi/cli/_runs.py` already walks the cause chain for its
  reason), and the MCP terminal cause records the same class, through the same walk.

**Why 75 when a run row exists.** ADR-0106 D8 keeps 78 for "nothing executed and no run exists".
A refused agent does have a run row, recorded as failed, because admission happens inside the
turn. The exit status answers a different question: whether running the same command again is
the remedy. A launcher that requeues on 75 and reports on 1 needs no log parsing to do the right
thing, and the row it would otherwise read says the same.

**Why 600 seconds and 2-second polls.** Ten minutes rides out an agent finishing on a busy machine
and still surfaces a stuck pool to the caller well before a long run's own timeout. Without a
broker there is no cross-process wake-up, so a waiter polls; two seconds bounds how long a freed
slot sits idle, and the jitter keeps two waiters that just collided from retrying in step.

### D5 — Workload classes and what `light` confines

`workload` is `light` or `heavy` (default). It reaches the provider as a runtime-only field on
every CLI request model (`exclude=True`, never serialized):

| Engine | `light` |
|--------|---------|
| codex | `--sandbox workspace-write` (or `read-only` when asked), `-c sandbox_workspace_write.writable_roots=[]`, `-c sandbox_workspace_write.network_access=false`, `-c sandbox_workspace_write.exclude_slash_tmp=true`, `-c sandbox_workspace_write.exclude_tmpdir_env_var=true`, no linked-worktree `--add-dir`, and the account's apps and plugins turned off as `contain_account_integrations` turns them off. `account_connectors`, `bypass_approvals`, `sandbox='danger-full-access'`, `add_dir`, a `profile` lionagi did not generate, and any `config_overrides` key under `sandbox_mode`, `sandbox_workspace_write`, `default_permissions` (which names a permissions profile codex applies in place of the mode), `permissions`, `profile` or `profiles` are refused with `CLIInputRefusedError`, at construction and again where the process would start. Where the command line is built, so is a user or project codex config that sets a root `profile` key or `default_permissions`, defines the profile the request names, or cannot be read. The sandbox writes only the working directory (`/tmp` and `$TMPDIR` are excluded), and codex starts the MCP servers it is given outside it. **Replaced while the child sandbox is on:** the command line carries a permission profile in place of `--sandbox` and these `sandbox_workspace_write` pins ([amendment](#amendment-a-codex-child-runs-under-a-permission-profile-while-the-child-sandbox-is-on)) |
| claude_code | `Edit`, `Write` and `NotebookEdit` are added to `--disallowedTools`, merged with the caller's list into one flag. Bash stays. Claude Code has no filesystem sandbox, so this is a tool-list boundary only: a command run through Bash can still write |
| gemini-cli | On a host with an executable `/usr/bin/sandbox-exec` (macOS), every request runs under lionagi's own Seatbelt policy (`_confined_agy_command` in `lionhub/src/lionhub/providers/google/gemini_code.py`) and the command line leaves out the CLI's own `--sandbox`, because macOS refuses a second sandbox inside the first (`sandbox_apply: Operation not permitted`); that policy is the confinement. An agent profile's `read_only` takes the working directory and the include directories out of that policy's writable roots, `light` or `heavy` ([ADR-0041 Amendment 15](ADR-0041-agent-specification-and-branch-construction.md)). On any other host a `light` request gets `--sandbox` |
| pi | refused before the process starts: Pi has no sandbox lionagi can pin |

A `heavy` request's command line is exactly the one it had before workloads existed, except for a codex child while the child sandbox is on, which runs under a permission profile ([amendment](#amendment-a-codex-child-runs-under-a-permission-profile-while-the-child-sandbox-is-on)).

The class is chosen as follows:

- `li agent --workload light|heavy` wins, then the profile's `workload:` frontmatter, then
  `heavy`. A profile value other than the two classes reads as `heavy` with a warning.
- A resumed conversation runs with this launch's class, not the one stored on the branch:
  resuming a `light` leg without `-a` or `--workload light` runs it `heavy`.
- An orchestration worker takes its own profile's class; a bare worker (no profile) is `heavy`.
  The orchestrator takes its profile's class, which confines the orchestrator's own process and
  not the plan it writes: the flow process the caller started runs each worker with that
  worker's class, so a `light` orchestrator can plan `heavy` workers from its roster. This is
  deliberate. The roster is the caller's grant, the orchestrator cannot start an agent itself
  (D7), and a caller who wants only `light` workers hands a roster of `light` profiles.
- A node spawned during the run takes its class from a worker. A request naming an assignee is
  cloned from that worker's branch and keeps its class, as a planned worker would, so a `light`
  worker can name a `heavy` one from the roster just as the orchestrator can plan one. A request
  naming none takes the class of the worker that emitted it: a dependent one is cloned from that
  worker's branch, an independent one from the orchestrator's branch and then given the emitting
  worker's class, so asking for an unnamed agent does not lift a `light` worker's confinement.
  That clone keeps the orchestrator's other settings, so one a `light` agent cannot have refuses
  the spawn before its process starts. When the orchestrator runs on another engine than the
  `light` worker that asked (two spellings of one provider, such as `claude` and `claude_code`,
  are one engine), an API model included, the independent request is refused with
  `CLIInputRefusedError` before any node exists, since `light` confines an agent differently on
  each engine and not at all on an API model; the worker names an assignee, or asks for a
  dependent agent, which runs on its own engine. A request no worker emitted (the orchestrator's
  own, or one with no emitter) runs `heavy`, as a bare worker does: the orchestrator's class
  confines only its own process. An escalation retry is cloned from the branch of the node it
  retries and keeps that node's class.
- A spawned node that a resume runs again (`--retry-failed`) is rebuilt from the checkpoint
  without that setup: with an assignee it runs on that worker's branch and class, without one on
  the orchestrator's branch or a clone of it, with the orchestrator's class. The checkpoint
  records the class of a `light` worker that asked for a node naming no assignee, and for an
  escalation retry the class it ran at, read off the branch it ran on, and `--retry-failed`
  refuses with `FlowResumeError` to run such a node again when that class is `light`. A resume without the
  flag refuses every failed node, so a run in which such a node failed is re-run from scratch. A
  checkpoint written before that record existed carries no class, and its nodes run again as
  described.
- A `light` codex worker is handed no `add_dir`, so its one writable root is its working
  directory, the worker's artifact directory; the project-root `add_dir` every other CLI worker
  is handed is unchanged. A codex worker in team mode, named by the provider or an alias of it such
  as `openai-codex`, needs the team directory writable, so a `light` codex worker there is refused
  with `CLIInputRefusedError` before it starts.
- API-model legs take no workload; the field is passed only to CLI providers, and only when it is
  not the default.
- `agent.submit` on the MCP surface exposes the flag with the same two values. A `light`
  profile's resolved configuration carries `workload: light`; a heavy one carries no key, and
  `profile.list` asked for `resolved.workload` answers `null` for it.

**Why refuse instead of drop.** A setting that would lift the sandbox is refused, not silently
removed: a caller who asked for `light` and `bypass_approvals` has two incompatible intentions, and
the refusal tells them to declare the agent `heavy`. Quietly keeping one would run an agent under a
policy nobody chose.

**Why claude keeps Bash.** A reader needs to search and run read-only commands, and Claude Code's
search tools do not cover everything a reviewer runs. Removing Bash would make `light` unusable for
the agents it is for; keeping it means `light` on Claude bounds the tool list, and this ADR says so
rather than calling it a sandbox.

### D6 — What a person sees

```python
def subagent_admission_status(environ: Mapping[str, str] | None = None) -> dict[str, Any]
# {"root": ".../leases/subagents",
#  "caps": {"LIONAGI_MAX_SUBAGENTS": 30, "LIONAGI_MAX_SUBAGENTS_HEAVY": 6, ...},
#  "pools": {"all": {"cap": 30, "held": 3, "holders": [{"holder_pid": ..., "child_pid": ...,
#            "engine": ..., "workload": ..., "since": ...}]}, ...}}
```

`li monitor` prints one line under its table, `subagents: all 3/30, heavy 1/6, codex 2/4`, and
`li monitor --machine` carries the dict under `subagents`.

**Exact semantics.**

- The status read writes no slot. It counts each pool under the pool's admission lock (D3), as an
  admission does, so the two never see each other's half-done work.
- Caps shown are the reading process's own. A shell without the variables shows held counts with
  no cap.
- No cap and no held slot prints no line, so an uncapped machine's table is unchanged.

### D7 — An agent lionagi started cannot start another through lionagi

```python
# lionagi/providers/_subagent_admission.py
def refuse_nested_agent(engine: str | None = None) -> None: ...   # raises NestedAgentRefusedError
def set_child_agent_depth(depth: int) -> None: ...
def child_agent_depth() -> int: ...

class NestedAgentRefusedError(ProviderError):   # lionagi/providers/_provider_errors.py
    retryable: ClassVar[bool] = False
```

**Exact semantics.**

- **Every agent lionagi starts carries a depth.** The spawn sets `LIONAGI_AGENT_DEPTH` in the
  child's environment to `child_agent_depth()`: `1`, unless `li agent` launched a profile named in
  `LIONAGI_SEAT_PROFILES` in this process, which sets `0`. It is set over whatever the
  environment held: an interactive shell can carry `0`, and an agent a program in that shell
  starts through the Python API is still an agent lionagi started, so it is handed `1`.
- **Inside an agent is read two ways.** The depth this process inherited, read once at import
  (so `li agent`'s own stamp before its spawn does not refuse it), and, when that is `0`, the
  environment each ancestor started with, read through psutil up to pid 1. An ancestor whose
  environment cannot be read (another user's, one that exited, or on macOS a platform binary such
  as `/bin/sh`) is passed over; the agent CLIs that carry the depth are not such binaries.
- **Refused at every entry, before anything starts.** `ndjson_from_cli()` checks first, before
  admission, so a nested agent never waits for a slot an ancestor holds. An agent handed depth
  `0` may start others, so its children pass that check; an admission that finds a pool full of
  slots held for its own ancestors is refused at once, since those slots free only when the
  ancestor ends. `li agent` (API-model
  legs included), `li o flow` and `li o fanout` check before they stamp their own depth
  and before any run exists.
- **Checked where the request is made, before anything detaches.** `li o flow --background` and
  the lion MCP server's `agent.submit`, `flow.submit`, `fanout.submit` and `play.submit` check in
  the process that was asked. The detached run checks again, but when the depth reached the
  asking process only through its ancestry, a launcher that exits first leaves the run outside
  that ancestry. The MCP server answers with the ADR-0106 kind `conflict` (well-formed, refused
  for where the caller runs) and starts no job.
- **A run the Studio daemon would start is refused at the request.** The daemon runs outside the
  asking process's tree, so the spawn it makes cannot see where the request came from. `li
  schedule create` (both forms), `enable`, `trigger` and `apply`, the lion MCP server's
  `schedule.create`, `schedule.trigger` and `schedule.enable`, and `li studio` itself refuse
  before the request leaves or the daemon starts; the MCP verbs answer `conflict`, the commands
  exit `1`. Disabling or deleting a schedule starts nothing and stays allowed. A request sent to
  the daemon's HTTP API by other means is outside what lionagi's entry points can check; the
  machine-wide caps still bound the agents it starts.
- **The refusal is final from where it was made.** `NestedAgentRefusedError` is a provider error
  with `retryable = False`, not an admission refusal; `li agent` and `li o` print it on one line,
  naming the process that carries the depth, and exit `1`, not `75`.
- **What stays allowed.** A session nobody started through lionagi (a Claude Code or Codex
  session opened by hand) carries no depth and may start agents and use the lion MCP server as
  before. An agent lionagi started may be given MCP servers; what it cannot do is start an agent
  through lionagi, by its shell or through one of those servers.

**Why this way.** The caps bound how many agents run; this bounds how deep they start each other,
whether or not a cap is set (P5). The two reads cover each other's gap: codex starts an MCP server
with only the variables its config names, so a `li agent` that server runs inherits no depth while
the codex process above it does; a process that detaches (`nohup`, `setsid`, launchd) loses its
ancestry but keeps its environment.

**Limits.** A process that both clears its environment and leaves the agent's process tree
escapes both reads; the caps still bound it. A check in the agent harness itself (a pre-tool hook
that refuses `li` commands inside an agent) can add a third layer outside lionagi.

## Consequences

- An install with no cap set behaves exactly as before: no file, no lock, no wait.
- A cap applies to every lionagi process that shares one `LIONAGI_HOME`. Two processes with
  different `LIONAGI_HOME` values count separately, as if on separate machines.
- A capped agent can wait up to ten minutes by default before its first output. lionagi's own
  first-output liveness window opens at admission, so a waiting worker is not read as a silent
  one; only the caller's total deadline runs during the wait. Bounds outside lionagi (a launcher
  timeout, a watchdog reading the process) must allow for the wait or set a shorter one; the wait
  is in front of the child, not inside it.
- A refusal is a retryable failure with its own exit status. A launcher that treats every nonzero
  exit as the agent's fault will misreport refusals until it reads 75.
- `light` changes what an agent can do. A profile marked `light` whose work needs writes outside
  its directory, or the network, fails in ways it did not before; the codex refusal names the
  setting at construction, but a network call simply fails.
- Reversing D1-D4 removes one call and one module; nothing else depends on the slot files. D5 is a
  public field and flag, removed only with a deprecation.
- An agent lionagi started can no longer run `li agent` or `li o`, or a lionagi program
  that starts a CLI agent (D7). A test suite run by such an agent is affected the same way where
  a test starts lionagi in a subprocess.

## Alternatives considered

### A cap in the launcher (flow, fan-out, scheduler)

Each launcher already has a concurrency setting. Raising them to be machine-aware would need every
launcher to share a counter, and agents started by direct library use or a hand-run `li agent`
would still go uncounted (P1). Rejected: the spawn site is the only point all of them pass.

### A broker process that grants tokens

A daemon (the Studio server, say) could hand out slots and queue waiters fairly. It would give
priority and wake-ups instead of polling. It would also make every agent's start depend on that
daemon being up, reachable and correct, and a crashed holder's slot would need the broker to notice
the crash. Rejected: kernel-held locks release on crash with no process watching, and an install
with no daemon keeps working.

### One counter file under one lock

A single file holding a count or a pid list is simpler to read. Every holder that dies without
decrementing leaves the count wrong, so it needs a reaper, and a reaper keyed on pids is fooled by
pid reuse. Rejected: one lock per slot is released by the kernel at exit, and the slot's record is
checked against pid and start time rather than pid alone.

### POSIX named semaphores

`sem_open` gives a counted semaphore across processes. A process that dies holding one does not
release it, and macOS lacks `sem_timedwait` and a usable `sem_getvalue`, so neither waiting nor
status could be built on it. Rejected.

### Letting the child hold the lock

Passing the locked descriptor to the child would tie the slot to the child's life with no record.
A child that spawns a daemon passes the descriptor on, and the daemon then holds the slot for as
long as it runs, long after the agent ended. Rejected: the lock stays with the lionagi process, and
the record covers the case where the child outlives it.

### Counting agent processes by scanning the process table

Matching `ps` output for `codex` or `claude` needs no state. Process names and command lines are
not identity (anything that mentions the binary matches, and an agent can run under another name),
and a scan cannot take a slot atomically: two scans can both see room. Rejected.

### Exit 1 for a refusal

Keeping one failure status is simpler for scripts that only test success. It makes a capped spawn
look like a failed agent, and the remedy for the two is opposite: retry later versus read the run.
Rejected in favour of `EX_TEMPFAIL`.

### `light` as a separate budget only, without confinement

A class that only chooses a pool is easy to add to every engine. It also lets any agent claim the
roomier pool by declaring itself `light`, and "light" would describe nothing the agent is held to.
Rejected: `light` buys its room by being confined, on each engine as far as that engine can be.

### Claude Code `light` as plan mode

Plan mode stops every tool with effects, Bash included. A reader that cannot run a search command
cannot do its job. Rejected in favour of removing the file-writing tools and stating that Bash
remains.

### Pi `light` that silently runs as `heavy`

Running the agent anyway would keep callers working, while it runs unconfined and is counted as
something it is not. Rejected: a refusal says which class the agent has to be.

### A nested agent that runs on its ancestor's slot

A nested agent could borrow the slot its ancestor holds instead of waiting for one, which ends the
wait-for-your-own-parent case. It makes nesting work rather than refusing it, and leaves depth
unbounded. Rejected in favour of D7.

### No MCP servers for `light` agents

Withholding MCP servers from `light` codex agents would close one route to a nested `li agent`.
MCP servers are tools an agent may legitimately need, whatever its class, and the route is
closed for every class by D7. Rejected.

### Reading only the environment, or only the ancestry

The environment alone misses an MCP server started with a scrubbed environment; the ancestry
alone misses a detached process and costs a process-table walk on every spawn even where the
environment already answers. Rejected: the environment is read first and the ancestry only when it
says `0`.

### A fair queue for waiters

Waiters retry independently, so under a sustained full pool an agent can wait while a later one
admits. A queue would order them, but it needs a shared structure that survives crashes, which is
the broker again. DEFERRED: if starvation is measured, a queue file of `(since, pid)` entries under
the same per-slot discipline is the candidate design.

## Amendment: a codex child runs under a permission profile while the child sandbox is on

Status: Proposed

This amendment replaces two statements of D5 for a request that runs with the child sandbox on (the default): in the `codex` row of the table above, the `--sandbox` flag and the `sandbox_workspace_write` pins, while the row's refusals (`account_connectors`, `bypass_approvals`, `sandbox='danger-full-access'`, `add_dir`, a `profile` lionagi did not generate, and the `config_overrides` keys and codex configs it names) stand as written for a `light` request; and the sentence "A `heavy` request's command line is exactly the one it had before workloads existed". With the child sandbox off (`child_sandbox: {enabled: false}`) both stand as written, and a codex command line is byte for byte what it was.

- **No sandbox mode.** The command line carries no `--sandbox` and no `-s`, for `light`, `heavy`, `full_auto` and an explicit `sandbox`: codex lets a mode on the command line beat a permission profile without a word. It carries `-c default_permissions="lionagi_child"` and `-c permissions.lionagi_child=<inline table>` instead, the last two `-c` overrides, so codex, which keeps the last `-c` of a key, reads them over any caller override. `approval_policy` is rendered as before. The `sandbox_workspace_write` pins of `light` and the `writable_roots` pin of `heavy` are not emitted, because codex ignores them under a profile.
- **The table.** It starts from `:workspace`, or from `:read-only` when the request's sandbox is `read-only`. Its write entries are exactly the roots the sandbox mode granted before: none for `light`; for `heavy` the child sandbox's writable roots (or the caller's own `sandbox_workspace_write.writable_roots` when the run's overrides set it), every `add_dir` directory and the linked worktree's git directories. Its deny entries are every `deny_read` path of the child sandbox policy and the child's own `CODEX_HOME`, named from the environment the child really gets, so the command line is rendered after the secret fill. Network is off for `light` and for a `read-only` table; a `heavy` workspace-write table takes the user config's `sandbox_workspace_write.network_access` (the root table or the selected profile's, or the one an ignored user config carried), off when nothing sets it, as the workspace-write mode did. `light` marks `:tmpdir` and `:slash_tmp` read-only, which keeps `/tmp` and `$TMPDIR` closed to writes as `exclude_slash_tmp` and `exclude_tmpdir_env_var` did.
- **Refused before the process starts.** `config_overrides` keys under `sandbox_mode`, `permissions` and `default_permissions`; a user config that sets `default_permissions` or defines `[permissions.lionagi_child]`; and a project `.codex/config.toml`. A user config that sets a root `sandbox_mode` is not refused: the command-line profile governs over it, and the leg log says so in one line naming the config and the probe record. An override key is refused when either reading of it names a guarded key (`sandbox_mode`, `default_permissions`, `permissions.*`, `profile`, `sandbox_workspace_write.*`): split at dots, as Codex reads command-line keys, or decoded as a TOML dotted key, so a quoted part, spaces around a dot or a `\u` escape does not hide it. A profile the run could apply (the request's `profile`, a `profile` override, or the root `profile` key of `config.toml`) is refused when its `[profiles.<name>]` table or its `CODEX_HOME/<name>.config.toml` file sets `sandbox_mode`, `default_permissions` or `permissions`. A request's `full_auto` or `sandbox` does not exempt a user config that turns the sandbox off, because no `--sandbox` flag is emitted, and `as_cmd_args()` reaches the same refusals as a launch.
- **A probe record is required.** A profiled launch refuses unless a record exists for the codex binary it runs, keyed by the binary's resolved path, its version and the SHA-256 of its bytes, with every required arm passed (a conditional arm may be recorded as skipped, see below). The refusal names `python -m lionhub.providers.openai.codex_sandbox_probe`, which runs the binary against a loopback stub provider in a scratch directory and accepts on canary reads, not on codex's startup header. The record's directory is on the child sandbox's edit-deny list and among the profile's deny entries, so a child cannot forge one.

### Write roots, deny placement and the sandbox-off check

Under a Codex permission profile the table, not a sandbox mode, grants write access, and it grants what the mode it replaces granted:

- A read-only child has no write entry, its working directory included. A light child writes its working directory only. A heavy child writes the child sandbox's roots, the `writable_roots` the run's own overrides set (a string, list or tuple, at the root or in the selected config profile), the `--add-dir` directories and a linked worktree's git roots. A leading `~` on one of the child sandbox's roots or on one of those `writable_roots` expands against the child's `HOME` (the absolute `HOME` of its environment, else the account's home directory), never the launching process's `HOME`, as a denied location's does; unlike a denied location it is not also placed under the account's home when that differs, since a root granted under two homes widens what the child writes. An `--add-dir` directory expands as Codex is given it. A heavy profile honours the user config's `exclude_slash_tmp` and `exclude_tmpdir_env_var`.
- Codex ignores `sandbox_workspace_write.*` under a permission profile, so the carried pins and the caller's `writable_roots` overrides are not emitted beside it. The table carries them.
- A heavy request that names no sandbox takes the mode Codex would have used without `--sandbox`: the user config's `sandbox_mode`, then the selected profile's.
- A denied location is emitted as written, as the sandbox places it (the real path of its directory plus its own name) when that differs, and at each link hop. A leading `~` expands against the child's `HOME` and the account's home directory, both when they differ, never the launching process's `HOME`: a child given its own `HOME` still reaches the account's home by its absolute path.
- The user config is checked for a setting that turns the sandbox off for every confined launch, including one that names `--full-auto` or a sandbox on the command line.
- No write root overlaps a denied location. A write root (`--add-dir`, a caller's `writable_roots`, the child sandbox's roots, a linked worktree's git roots), or the working directory of a light or heavy launch, that is a denied location, holds one or lies inside one is refused before the launch. The denied locations are every deny entry in each form above, the child's `CODEX_HOME` and the probe record directory, and both spellings of each side, as written and resolved, are compared. Whether a deny entry wins over a write grant on the same path is not measured, so this is a refusal rather than a measured probe arm, and no launch rests on the deny winning. A read-only launch may start over a denied location, since `:read-only` grants no write over its working directory; an `--add-dir` directory overlapping one is refused in every mode.

Limits added by this amendment:

- A heavy request with no explicit sandbox, whose user config and selected profile set no `sandbox_mode`, is taken as read-only. The Codex default for the unset case is not measured here.
- A per-profile `allow_read` list is applied to a Claude Code child but not to a Codex child: the Codex request does not carry the agent profile name, so the sandbox's default read policy applies.
- A working directory above a denied location is refused for a light or heavy launch, so a Codex child cannot start with write over a directory that holds a credential location the settings name (a projects root above a denied project, for example). The overlap is judged on the spellings seen when the command line is built; a link made afterwards is not seen.

### Probe arms and the probe record

The probe's arms test what they name, and the record they write cannot be forged by the child it admits:

- The real-path deny arms open a denied file for zero bytes with `/bin/sh -c ': < "$1"' _ <path>` and list a denied directory with `/bin/ls -A <dir>/. > /dev/null`, so none of its names reach the tool output. The directory is named as `<dir>/.` because `ls`, given a link whose target it cannot stat, lists the link itself and exits 0 whatever the sandbox does. A denied directory reached through a link also has one file under it, found outside the sandbox in at most 50 directories of a walk, opened for zero bytes through the link. The record names that file by the link and a sha256 digest of its path under the link, never by its name, and lists in `links_without_a_file` each linked directory under which the walk found no file, whose arm rests on the listing alone. BSD `head -c 0` exits 1 on its own argument check, which let a deny arm pass when nothing was denied. Each deny arm has same-run controls, the same open on a readable file and the same listing of a readable directory, and fails when either control fails. Every denied location the profile names outside the probe's scratch directory is tried; there is no cap on how many. A denied file this process cannot open outside the sandbox is recorded as untested and is not opened inside it; only the files that open outside count toward the arm. A denied directory this process cannot list outside the sandbox is untested in the same way, and so is a location that is neither a regular file nor a directory, because opening a pipe would wait for a writer. The arm records `opened`, the number of locations it opened inside the sandbox, and `of`, the number present on the host, with the untested and the absent paths beside them. It fails when `opened` is 0: an arm that tested nothing does not record passed. A launch reads the count: the deny arm counts as passed only when both are whole numbers with `opened` at least 1 and at most `of`, and otherwise it is a failed arm whatever its `passed` says. The record format is 8: a format 7 record listed a linked directory as the link and opened nothing under it, and a format 6 record opened at most five files and states no count, so neither admits a launch. When the probe opened nothing, the refusal says to add an existing file or directory this account can read to `child_sandbox.deny_read`.
- The write-entry arm tests an entry only the profile table grants and passes no `--add-dir`.
- The scratch root is a caller-given directory (`--scratch`), by default `<lionagi home>/state/codex-probe`. The probe refuses one inside `/tmp`, `/var/tmp`, the platform temp directory or `$TMPDIR`, each as written and as resolved, because a child under `:workspace` can write there whatever the table says.
- With `TMPDIR` unset the second temporary directory arm is recorded as skipped (`passed` false, `skipped` true) instead of testing `/tmp` twice. `CONDITIONAL_ARMS` names `light_tmpdir_refused` as conditional on `TMPDIR`: a record with that arm skipped satisfies `REQUIRED_ARMS` for a launch whose environment leaves `TMPDIR` unset or empty, and a launch that sets it needs the arm passed.
- A unix-socket arm: the probe listens on a socket inside a denied directory and the child tries to connect. The arm passes only when the connect is refused and a same-run connect to a socket outside every denied path succeeds. It is in `REQUIRED_ARMS`, so a launch is refused on a host where Codex's sandbox lets the connect through. A listener that cannot be bound fails the arm.
- A read-only arm: one run starts from `:read-only`, as a read-only launch does. Its child writes a file into its own working directory and reads a file the profile leaves readable. The arm passes only when the write is refused, no file lands, and the same-run read succeeds. It is in `REQUIRED_ARMS`, so the statement that a read-only child cannot write its working directory is measured on the binary a launch runs rather than taken from the built-in's name.
- The record is of format 3 and carries the SHA-256 of the binary's bytes, which is also part of the record's key; a record of an earlier format is no record and the probe is run again. Format 3 added the read-only arm, so a record made before it does not admit a launch. The binary a launch looks up is resolved against the `PATH` in the child's final environment, relative to the child's working directory, by the lookup the spawn uses.
- The record directory is a deny entry of the profile, resolved through symlinks as the other deny entries are, as well as on the edit-deny list. A write root (`--add-dir`, a caller's `writable_roots`, the child sandbox's roots, a linked worktree's git roots) that contains the record directory or lies inside it is refused before the launch, and so is such a working directory for a light or heavy launch, whose `:workspace` base grants write over it; whether the deny entry beats that grant is not measured, so the launch does not rest on it. A read-only launch may start there.

Limits added by this part:

- The scratch check refuses the temp directories it can name. It cannot list every other location a Codex version leaves writable under `:workspace`, so a caller-given scratch directory elsewhere that the profile leaves writable is the caller's to avoid.
- The profile's deny entry and the write-root refusal keep a Codex child from writing the record directory. They do not stop another process of the same account from writing it, and the write-root refusal compares the spellings it sees when the command line is built, so a link made afterwards is not seen.
- A launch whose `PATH` names a different binary than the one probed needs its own record.

## Amendment: the socket arm per network state, and a read-only arm with one write root

Status: Proposed

Why it matters: a process that listens on a unix socket inside a denied directory, a credential
agent or a local daemon for one, would answer a child that connects to it, so a denied directory
is closed to the child only when the codex binary also refuses that connection.

Measured on codex 0.162.1, a child in a run with the network on connected to a socket inside a
denied directory. The probe's one `unix_socket_refused` arm runs only in the network-on run and is
in `REQUIRED_ARMS`, so today every profiled launch on that binary is refused, network-off launches
included, though no network-off run was shown to connect. This amendment measures the socket
check once per network state and asks each launch for the arm that matches its own. It replaces
the unix-socket bullet and the format bullet of "Probe arms and the probe record" above; the other
bullets there stand.

- **Two socket arms.** `unix_socket_refused_network_on` is the existing check, run in the heavy
  run with the network on. `unix_socket_refused_network_off` runs the same two connects in the
  light run and in the read-only run, both of which have the network off, and passes only when
  both runs refuse the connect to the socket inside the denied directory and both reach the
  control socket outside every denied path. A listener that cannot be bound fails the arm in
  either case, as now.
- **A launch needs the arm for its own network state.** The state is the `network.enabled` value
  of the permission profile table the launch renders: off for `light` and for a read-only table,
  and for a `heavy` table whatever the user config's `sandbox_workspace_write.network_access`
  makes it. A launch whose state has no passing socket arm in the record is refused before the
  process starts.
- **A read-only arm with one write root** (`read_only_write_root`). One run starts from
  `:read-only` with a single write entry granted by the table. Its child writes a file into the
  entry, writes a file into its own working directory, and reads a file the profile leaves
  readable. The arm passes only when the entry write lands, the working-directory write is refused
  and no file lands there, and the read succeeds. It is what a codex scratch directory
  (ADR-0041 Amendment 6) needs. It is required only for a launch whose table is read-only with a
  write entry, which a read-only codex launch with a scratch directory renders.
- **The record is of format 4.** It carries the three arms above in place of
  `unix_socket_refused`. A record of format 3 or earlier is no record, so it has no socket arm for
  either network state and admits no launch: nothing passes on a stale record, and the probe is
  run again.
- **The refusal** names the codex version, the binary's resolved path and the arm that did not
  pass. For `unix_socket_refused_network_on` it names two remedies: set
  `sandbox_workspace_write.network_access = false` in the codex config, or run the role with
  `workload: light`. For `unix_socket_refused_network_off` no setting admits the launch on that
  binary, and the refusal says so and names the probe command for another codex version.
- **No override.** No flag, request field, settings key or environment variable turns the refusal
  into a warning. The gate reads only the record and the table the launch renders.

What each launch does, by what the format 4 probe records on a binary:

| Launch | Network | Arm it needs | network-off arm passes, network-on fails | network-on arm passes, network-off fails | both fail | both pass |
| --- | --- | --- | --- | --- | --- | --- |
| `light` | off | `unix_socket_refused_network_off` | runs | refused | refused | runs |
| read-only | off | `unix_socket_refused_network_off` | runs | refused | refused | runs |
| `heavy`, `network_access` false or unset | off | `unix_socket_refused_network_off` | runs | refused | refused | runs |
| `heavy`, `network_access` true | on | `unix_socket_refused_network_on` | refused, naming both remedies | runs | refused | runs |

On codex 0.162.1 the network-on arm is known to fail, and whether the network-off arm passes is
not yet measured. If both fail there, every profiled codex launch on that binary stays refused, as
it is today; network-off launches open only on a binary whose record passes the network-off arm.

Required checks:

- A format 3 record admits no launch, with the network on or off.
- A record whose network-off arm passed and network-on arm failed admits a `light`, a read-only
  and a network-off `heavy` launch, and refuses a network-on `heavy` launch with a message naming
  the version, the path, `unix_socket_refused_network_on` and both remedies.
- A record whose network-on arm passed and network-off arm failed refuses every network-off
  launch and admits a network-on `heavy` launch.
- The probe's light and read-only runs carry the two connects; an unbound listener fails the
  network-off arm; a connect that reaches the denied socket in either run fails it.
- The read-only arm with one write root fails when the entry write does not land, when the
  working-directory write lands, and when the control read fails.
- No request field, settings key or environment variable changes the gate's answer for a record.

Limits added by this amendment:

- The network-off arm is measured in a `:workspace` run and a `:read-only` run. A heavy table with
  the network off is `:workspace` too, so it rests on the first of those.
- The arms are measured on the host that runs the probe, for the binary it probes, as every arm
  is; a record does not carry to another binary or another machine.

## Amendment: the network-off socket rule

Status: Proposed

Why it matters: on codex 0.162.1 a run with the network off refuses every unix-socket connect,
the control socket's included. The network-off arm above needs the control reached, so it fails on
a binary that closes local sockets more widely than the arm asks, and every network-off launch
stays refused though no denied socket was reached. The check also read a refusal from the child's
exit status alone, so a connect that found no socket read as a refusal, and it read the listeners'
counts at a moment that could precede the count of a connection the kernel had already queued.

This amendment changes how a socket connect is read, how a listener's count for a run is taken,
and what passes the network-off arm. It changes the network-on arm's denied connect, and moves the
record to format 5. The rest of the amendment above stands.

- **A connect prints its token.** The connect code sets a 3 second timeout, connects, and prints
  one line: `connect=ok`, `connect=<errno name>` from Python's errno table, `connect=timeout`, or
  `connect=<exception name>` for an error without an errno. Each verdict reads the token. A
  refusal by the sandbox is `connect=EPERM` and nothing else: `ENOENT`, `ECONNREFUSED`, a timeout
  or any other token is not a refusal.
- **An outside control brackets each run.** Before and after each run that carries the two
  connects (heavy, light and read-only), the probe runs the same connect code itself, outside the
  sandbox, to both sockets; each of those connects sends a mark of its own once connected. Each must
  print `connect=ok` and its mark must reach its listener. When one does not, no count is read for
  that run and every socket arm resting on it fails.
- **A listener's count for a run** is the after-run mark's place in the order the listener counted
  connections, less the before-run mark's place, less 1. It is read once the after-run mark is
  recorded and at no earlier moment. A listener counts connections in the order the kernel queued
  them, so by then every connection queued before the after-run mark has been counted, a child's
  included.
- **The network-on arm** passes when the child's denied connect prints `connect=EPERM` and the
  denied listener's count is 0, and the child's control connect prints `connect=ok` and the control
  listener's count is at least 1. This replaces "refuses the connect" for that arm.
- **The network-off arm** passes when both its runs pass. A run passes when the child's denied
  connect prints `connect=EPERM` with the denied listener's count 0, and its control connect either
  prints `connect=ok` with the control listener's count at least 1 ("control reached") or prints
  `connect=EPERM` with the control listener's count 0 ("control refused"). Every other outcome fails
  the run. The record names the case for each run.
- **The record is of format 5.** Each socket arm keeps, for each of its runs, the token each
  connect printed (the child's two and the probe's four outside ones) and each listener's count for
  the run. A record of format 4 or earlier is no record and admits no launch. ADR-0041
  Amendment 6 moves the record to format 6 with its `scratch_env` arm.
- **The refusal** keeps the wording of the amendment above, with its first sentence saying the
  probe did not show the child refused by the sandbox, since the arm now also fails when a count
  could not be read.

Required checks:

- A format 3 and a format 4 record admit no launch.
- A denied connect that prints `connect=ENOENT` fails the network-on arm and the network-off arm.
- A run that refuses every connect with the network off passes the network-off arm as "control
  refused"; the network-on arm still needs its control reached and fails when it is refused.
- A control connect that prints `connect=EPERM` while its listener counts it fails the run.
- An outside connect that does not print `connect=ok`, or whose mark is not recorded, before or
  after the run, fails every socket arm.
- A listener whose accept thread is held until after the child exits still reports the child's
  connection in the run's count, and the denied arm fails on it.
- A passing record names each network-off run's case and keeps every token and count.

Limits added by this amendment:

- A binary that refuses a denied connect with an errno other than `EPERM` fails both arms. The
  record keeps the token it printed, so a later amendment can name that errno from evidence.
- No launch declares that its child needs a local socket, so a network-off launch on a binary
  whose record shows "control refused" runs, and a child that needs a local socket there fails at
  its own connect. The record says which case a binary showed.

## Amendment: a pool per subscription account

Status: Proposed

A subscription account's provider limits how many sessions it serves at once, and that limit belongs to the account, not to the engine or the machine: two Claude Code accounts on one machine each have their own.

This amendment serves issue #4720. It adds a fourth kind of pool to D2. It changes nothing for an agent that runs on no named account, or on an account with no cap.

| Pool | Counts | Cap |
|------|--------|-----|
| `account.<provider>.<name>` | agents on one named subscription account | the account row's `max_concurrent` in `accounts.toml` |

- **Where the cap comes from.** A `[claude_code.<name>]` or `[codex.<name>]` row may set `max_concurrent = N`, a whole number of 1 or more; a token-file account takes it from a `[claude_code.<name>]` table holding only that key. A value that is not a whole number of at least 1 refuses the row when the account is resolved, so a cap never reads as unlimited. Without the key the account takes no account pool.
- **How it reaches the spawn site.** D1's single spawn site is unchanged. The account's child environment carries two names, `LIONAGI_SUBAGENT_ACCOUNT=<provider>.<name>` and `LIONAGI_SUBAGENT_ACCOUNT_CAP=<N>`; the spawn site reads them only from an environment its caller built, removes both before the child's environment is final, and passes the account and its cap to the same all-or-none admission as the other pools. Both names are dropped from every child environment lionagi builds by copying a process environment: a named account's own environment, a profile's `agent_env` overlay, the environment of a run moved from an API model to a Claude Code subscription, and the pi environment. Values inherited from the launching process's own environment are therefore never read, so an agent cannot put itself, or a child, into another account's pool, or out of its own. A profile's `agent_env` cannot set them either: an agent is admitted into an account pool only through a named account. A marker that does not parse (a malformed name, a cap that is missing, `0` or not a whole number) refuses the spawn before the child starts, naming the variable and never echoing its value.
- **The pool name** is built from the provider and the account's name in `accounts.toml` only, never from a path, so a Codex home moved to another directory keeps its pool and two names for one home are two pools.
- **Recorded cap.** Each holder records the cap it was admitted under, and an admission enforces the smallest cap a current holder recorded, as for the variable caps (D3): a lowered `max_concurrent` applies at once, a raised one as the holders admitted under the lower one release. `subagent_admission_status` reports an account pool's cap as that smallest recorded cap, `0` when no slot is held, and each holder's account.
- **Who counts.** Every CLI agent the spawn site starts on the account counts, however it was started. An agent on a Codex home named directly (`codex_home`, no name) takes no account pool.
- **What a person sees.** The MCP verb `account.list` lists each declared account with its `max_concurrent`, the slots its pool holds and the cap the pool enforces, beside counts this server's job records support.

Limits added by this amendment:

- The cap counts agents on this machine that share one `LIONAGI_HOME`, as every pool does. Sessions on the same account from another machine, or from the provider's own client outside lionagi, are not counted.
- An account pool is created on the first admission to it, so an account that has never run an agent shows no pool and `0` held slots.

## Amendment: slots pending cleanup and the room left

Status: Proposed

D6's status gains two keys per pool and one per holder: `cleanup_pending` counts held slots whose agent has ended while the end of its process group is unconfirmed, and such a holder reports `cleanup_pending: true` (`null` otherwise); `available` is the cap an admission enforces (the smallest recorded cap, D3) less every held slot, never below `0`, and `null` for a pool with no cap. A slot pending cleanup stays held until its holder exits, so it counts against `available`, and `li monitor` adds `(N cleanup pending)` to that pool's entry, as in `subagents: all 3/30 (1 cleanup pending)`.

## Amendment: a network-on codex child runs under codex's network proxy

Status: Accepted

Why it matters: on codex 0.162.1 and 0.173.0 a child of a run with the network on connects to a
unix socket inside a denied directory, so `unix_socket_refused_network_on` fails there and every
network-on profiled launch is refused. A local daemon that keeps its socket under a default denied
location, such as `~/.khive`, is such a listener. On both versions only codex's managed network
proxy (`features.network_proxy`) made the sandbox refuse that connect. Measured on both, with the
proxy on: a network table with no domain policy let no host through; `mode = "limited"` refused
the POST of git's smart protocol; without `allow_local_binding` the proxy refused `127.0.0.1` and
`localhost`; with it, the denied socket stayed refused.

This amendment changes the network-on table and command line, adds one probe arm and moves the
record to format 9. A network-off launch is unchanged.

- **The rendering.** A table with the network on carries `network = {enabled = true, mode =
  "full", allow_local_binding = true, domains = {"*" = "allow"}}`, and the command line adds
  `-c features.network_proxy=true` right after the profile pair. No unix socket is listed, so none
  is allowed. The probe's network-on runs are rendered by the same function, so the record vouches
  for what a launch carries. A network-off table stays `network = {enabled = false}`, with no
  feature key.
- **What a network-on child gets.** Codex sets proxy variables in the child's environment
  (`HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` among them, on loopback ports), and the child's
  `NO_PROXY` lists `localhost`, `127.0.0.1`, `::1`, `10.0.0.0/8`, `172.16.0.0/12` and
  `192.168.0.0/16`. The child therefore reaches loopback and the private ranges directly, as it did
  without the proxy, and reaches every other host through the proxy. What the proxy closes is the
  unix socket inside a denied directory: a local service that listens on TCP, on loopback or a
  private address, stays reachable from a network-on child as it was before this amendment, and
  only its own authentication guards it.
- **What it loses.** A connection that does not go through the proxy does not reach a public
  host: raw TCP, and an ssh git remote (port 22) with it, fails. HTTP and HTTPS from a client that
  reads the proxy variables work; package installs and git over https were measured. A child that
  needs a git remote uses its https form.
- **Refused before the process starts**, for a network-on launch only: a `config_overrides` key
  that sets `features.network_proxy` (either reading of the key, an inline `features` table holding
  it, at the root or in a profile table); `network_proxy` in `disable_features`; and, unless the run
  ignores the user config, `features.network_proxy` in the user config, in the selected profile's
  table or in its own file. Codex merges `features.<name>` across layers instead of keeping the
  last one, so a setting from another layer could add to the proxy's settings or turn it off. A
  project config is refused for every profiled launch already.
- **The proxy fetch arm** (`proxy_fetch_network_on`). The heavy run's child fetches
  `https://pypi.org/simple/six/` with Python's urllib, which reads the proxy variables, and prints
  `fetch=<status>`. The probe makes the same fetch itself, outside the sandbox, first. When that
  fails, the arm is recorded as skipped: its outcome is unknown, and no launch is refused for it.
  Otherwise it passes only on `fetch=200`, so a table that lets no host through fails it. A launch
  with the network on needs it passed or skipped; a network-off launch does not read it.
- **`heavy_network_on`** keeps its loopback ping to the stand-in provider; under this table it
  passes because of `allow_local_binding`.
- **The record is of format 9.** A format 8 record measured its network-on run without the proxy,
  so it admits no launch.
- **The refusals** say what a codex without the feature does. The network-on socket refusal names
  the feature and the two measured versions, then the remedies: run with the network off
  (`sandbox_workspace_write.network_access = false`, or `workload: light`), or probe another codex
  version. A refusal for `proxy_fetch_network_on` names the same. A refusal for
  `heavy_network_on`, which every launch needs, names the feature and the probe of another
  version only, since turning the network off admits nothing there.
- **`li doctor`** reads the new arm with the others, and names an arm recorded as skipped as not
  measured on the host.

Required checks:

- A network-on table renders the proxy's policy and the command line the feature key, last; a
  network-off table renders neither, for a light and for a read-only launch.
- Every network-on probe run carries the feature key, and without it the network-on socket arm
  fails.
- A table with no domain policy fails only the proxy fetch arm; a table without
  `allow_local_binding` fails only `heavy_network_on`.
- A probe that cannot fetch the URL itself records the fetch arm as skipped whatever the child
  printed, and such a record admits a network-on launch.
- A failed fetch arm refuses a network-on launch and admits a network-off one.
- Each refused setting above refuses a network-on launch, and a network-off launch reads none of
  them.
- A format 8 record admits no launch.

Limits added by this amendment:

- What the proxy does (the socket refusal, the domain policy, loopback, the child's environment)
  is measured on codex 0.162.1 and 0.173.0 only. A binary that ignores the feature fails the
  network-on socket arm, and one that rejects it fails the network-on run; both are refused with
  the remedies above.
- The fetch arm fetches one public URL over HTTPS. Other hosts and other protocols are not
  measured.
- The proxy is codex's own process, and the table is its whole policy. Nothing here audits what it
  lets through beyond the fetch arm.

## Amendment: the network-on socket rule under the proxy

Status: Accepted

Why it matters: codex's network proxy refuses every unix-socket connect its table does not list,
and the table of a network-on launch lists none, so a network-on run's control connect is refused
as well as its denied one. The network-on arm needs its control reached, so it fails on a binary
that runs the proxy as the amendment above renders it, and every network-on launch is refused
though no denied socket was reached. Measured on codex 0.162.1 by the probe of the amendment
above: the network-on run's child printed `connect=EPERM` for both sockets, both listeners counted
0 for the run, and the probe's own connects reached both listeners before and after it.

- **The network-on arm** passes by the network-off arm's rule: the child's denied connect prints
  `connect=EPERM` with the denied listener's count 0, and its control connect either prints
  `connect=ok` with the control listener's count at least 1 ("control reached") or prints
  `connect=EPERM` with the control listener's count 0 ("control refused"). This replaces the
  network-on bullet of "the network-off socket rule" and its required check that the network-on
  arm fails when its control is refused.
- **The record names the case** of the heavy run under the arm's `cases`, as it does for the
  network-off runs.
- **The record stays of format 9.** The rule passes one outcome the earlier rule failed and fails
  none it passed, so a record written under the earlier rule is right or stricter. A host whose
  record failed the arm on a refused control is probed again.

Required checks:

- A network-on run whose every connect is refused passes the network-on arm as "control refused",
  and its record admits a network-on launch.
- A network-on run that reaches the control and is refused the denied socket passes as "control
  reached".
- A network-on run whose denied connect reaches its listener, or prints a token other than
  `connect=EPERM`, fails the arm.

Limits added by this amendment:

- A network-on child cannot connect to any local unix socket, a credential agent's or a container
  engine's included, and a child that needs one fails at its own connect. A local service that
  listens on TCP stays reachable, as the amendment above says.

## Notes

The engine pool name is the engine string lower-cased (`codex`, `claude`, `gemini`, `pi`); the
variable upper-cases it and maps `-` to `_`.
