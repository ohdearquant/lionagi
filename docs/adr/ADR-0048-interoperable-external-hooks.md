# ADR-0048: Interoperable external hooks (Claude Code / Codex hook contract)

- **Status**: Accepted, amended 2026-11-23 (Amendment 1), 2026-11-24 (Amendment 2) and 2026-12-03
  (Amendment 3)
- **Kind**: Aspirational
- **Implementation-status**: partial
- **Area**: hooks
- **Date**: 2026-07-12
- **Relations**: extends ADR-0047 (hook mechanism scopes — this ADR adds an external,
  cross-harness contract on top of the mechanisms ADR-0047 ratified; it does not move
  their ownership boundaries); builds on ADR-0095 (its D3 no-shell executable-adapter
  posture is adopted verbatim for hook commands); revisited by ADR-0120 (interception,
  observation, and durable-delivery planes) and ADR-0121 (authoritative action execution);
  Amendment 1 adds a per-leg `hooks_from` input to `agent.submit` and leaves hook
  rendering for CLI legs to ADR-0134; Amendment 2 adds a `require_hooks` profile key,
  checked at submit and at spawn for codex and API-model legs and refused for other
  providers until ADR-0134; ADR-0088 Amendment 2 makes D7's `li hooks trust`
  refuse inside a run the MCP server started with the `.lionagi` trust gate on; Amendment 3 adds
  `li hooks run`, which dispatches the `hooks_external` entries for a Claude Code or Codex session

## Amendment note (2026-08-16)

The Context and problem statements below describe the 2026-07-12 baseline. They are historical
motivation, not current-state claims: `lionagi/hooks/external.py`, configuration import/trust, and
conformance tests now exist as recorded in the implementation-status section. Residual design is
governed by ADR-0120/ADR-0121; no reader should implement the old “only external path” premise.

## Amendment 1 (2026-11-23): a leg takes its parent's deny rules and hooks from a file named at submit

**Status**: Accepted (2026-11-23).

Issue #4546 asks for "`hooks.import` over MCP, or `agent.submit(hooks_from=\"<config path>\")`,
snapshotted at submit like `mcp_config`", because "A deployment that delegates only through the MCP
server cannot give a leg its parent's deny rules without a shell step outside the server." A
caller-named `mcp_config` is not snapshotted today: `agent.submit` passes the named path through to
the child's `--mcp-config` (`lionhub/src/lionhub/serve/mcp/jobs.py::submit`, its branch for a
caller-named config), and only a config discovered from the launch directory is copied into the run
directory (the same function, through `_write_mcp_server_snapshot`). This amendment gives
`hooks_from` the snapshot the request asks for, with `prompt_file` as the precedent
(`lionhub/src/lionhub/serve/mcp/dispatch.py::_resolve_prompt`: an absolute path, read once at
submit, capped, empty refused). It does not change `mcp_config`.

Note (2026-11-23): `agent.submit` still passes a caller-named file through. The leg now copies the
set it was handed into its own run directory, and a resume replays that copy (ADR-0041
Amendment 8).

It adds to D6 and D7 and replaces nothing in them: `li hooks import`, the `hooks_external` block, the
D7 tiers and the loader rule stay as written.

### H1. Surface

`agent.submit` gains three inputs. Two name the file: `hooks_from`, the path of a hooks
configuration, and `hooks_from_format`, `claude` for a Claude Code `settings.json` shape or `codex`
for a Codex `hooks.json` shape, required whenever `hooks_from` is given. They mirror the source
argument of `li hooks import`. `li agent` gains no flag a person types: the submit hands the child its snapshot
through a flag hidden from help, as it hands `--mcp-submit-snapshot` today.

The third, `hooks_from_carry`, is a list drawn from `hooks` and `deny`, and defaults to both. `deny`
covers the file's `permissions.ask` rules too, which H3 carries as deny rules. A kind the caller
leaves out is not carried, and the submit result says it was left out at the caller's request. A
kind that is carried and cannot be applied still refuses the submit (H3, H5). Nothing is dropped
unless the caller names it, so D2's fail-loud rule holds, and the caller gains no access it lacked:
it could already submit the leg without `hooks_from`.

`hooks.import` and `hooks trust` stay unreachable from the MCP server
(`lionhub/src/lionhub/serve/mcp/verbs.py::FENCED_PATHS` and the absent `hooks import` entry in the
same file). Serving `hooks.import` would write the project's `.lionagi/settings.yaml`, a lasting
change that reaches the parent and every later run, and its entries still could not run without the
fenced trust step. `hooks_from` changes one leg only.

Schedules do not take `hooks_from` in this change. A schedule fire does not call `agent.submit`: it
starts `li agent` with only the agent, project, model and prompt
(`lionhub/src/lionhub/orchestration/scheduler/subprocess.py::build_argv`), and
`action_extra_args` refuses any token that begins with `-`
(`lionhub/src/lionhub/orchestration/schedule/action_validation.py::_validate_extra_args`), so no
schedule can carry the input. A schedule field for it, and the point at which a fire would read it, is a later decision.

### H2. Reading the file

The file is read once, at submit, under these rules. Every refusal names the rule it broke and the
path as given, and carries no bytes from the file: no parser excerpt and no offending value.

1. The path is absolute. `-` and relative paths are refused.
2. The server opens it once with `O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC` and calls `fstat`
   on that descriptor. A symbolic link as the last component is refused by the open. Links in parent
   directories are resolved, and the resolved path is recorded. `O_NONBLOCK` keeps a FIFO or a
   device at the path from holding the server before rule 3 refuses it.
3. The descriptor must be a regular file.
4. At most 256 KiB is accepted. The server reads at most the cap plus one byte from the descriptor,
   and a file that yields more than the cap is refused, never truncated. The size `fstat` reported
   is not used for this.
5. The bytes are UTF-8 JSON whose top level is an object. `NaN`, `Infinity` and `-Infinity` are
   refused, as `mcp_config` refuses them
   (`lionhub/src/lionhub/orchestration/mcp_config.py::_read_config`).
   A name repeated inside any object is refused: a parser that kept the last one would let a later
   entry replace a deny rule with no trace.
6. The accepted bytes are written into the run directory as a new file, created exclusively with
   owner-only mode. The run record carries the copy's sha256, the path as given and the resolved
   path. The leg reads only the copy. The leg and every resume hash the copy and refuse to start on a
   mismatch with the record. An edit to the original after submit reaches no leg.
7. There is no containment root: the path is the caller's, and the server can already read it. H3's
   report, which names only known keys, keeps the result from listing the keys of an arbitrary JSON
   file.

### H3. What is carried, what is reported, what refuses

Three keys are guards: `hooks`, `permissions.deny` and `permissions.ask` (the last two in a Claude
Code file only; a Codex `hooks.json` has no permission rules). Every other key is not a guard.

- A key that is not a guard is not carried, and the submit result reports it. The result names a key
  only when it is in a fixed list of Claude Code settings keys kept beside the parser (among them
  `model`, `env`, `apiKeyHelper`, `sandbox`, `disableAllHooks`, `permissions.allow`,
  `permissions.additionalDirectories` and `permissions.defaultMode`); any other key is counted, not
  named. Nothing that widens a leg's access is carried.
- An ask rule is carried as a deny rule. D5 already settles what `ask` means where no one can
  answer: it fails closed and is treated as `deny`. Each ask rule is rendered through H6 like a deny
  rule, and the submit result reports the count: "N ask rules rendered as deny: a leg has no one to
  ask".
- A guard that cannot be carried refuses the submit. That is a hook entry the D6 translator would
  reject (an event with no seam under D2, a command that cannot become an argv vector under Dv1-3,
  an empty argv under D4, a handler type other than `command`); a hook entry, deny rule or ask rule
  for a provider that cannot apply it (H5); and a deny or ask rule that H6 refuses. The refusal
  names the entry by event or list and its index and gives the reason; it quotes no content. A leg
  that starts without a guard its caller believes attached is the failure D2 exists to stop.
- A guard kind the caller leaves out through `hooks_from_carry` (H1) is neither carried nor refused,
  and the result names it as left out at the caller's request.

`li hooks import` keeps its own behaviour, reporting a rejected entry and importing the rest; the
refusal above applies to `hooks_from` only.

### H4. Trust

A deny rule only narrows what a leg may do, so it needs no trust record. A hook command runs code
with the account's authority, so every hook entry carried from a `hooks_from` file is tagged
`source: imported:<format>` and falls in D7's `imported` tier: it runs only when a
`trusted_hook_commands` record matches its argv hash, resolved executable path and content digest,
as the loader checks today (`lionhub/src/lionhub/hooks/external.py::_trust_status`).

- The submit checks every hook command against the records and refuses on any command without a
  match, naming `li hooks trust` as the step and quoting nothing from the file. Execution checks
  again through the private-copy binding that D7's implementation already uses.
- `li hooks trust` gains `--from <path> --format claude|codex`. It reads the named file under the
  H2 rules and through the same translator, lists the commands that have no matching record, and
  records approval on confirmation, so a person can trust a file that was never imported. It is a
  CLI step only: `hooks trust` stays in the MCP server's fenced set, and the MCP path never records
  trust. An agent can attach only commands a person has already approved.
- A hook command is refused at submit when its resolved executable, or any argument that names an
  existing file, lies inside a directory the leg can write: its working directory, the child
  sandbox's `allow_write` roots and the run's scratch directory. The digest check at execution does
  not stop a leg that rewrites its own guard during the run, and an interpreter argument
  (`uv run guards/check.py`) would otherwise put the guard's code outside what the record pins.
  A relative argument is resolved, like a relative executable
  (`lionhub/src/lionhub/hooks/external.py::resolve_hook_executable`), against the directory the
  hook runs in: for a leg, its working directory `AgentSpec.cwd`, which
  `lionhub/src/lionhub/agent/factory.py::_wire_external_hooks` passes to each hook (the process's
  own directory when it is unset). So a relative argument naming an existing file in that tree is
  always refused. The check narrows what a leg can rewrite under its own guard; it does not prove
  the guard's code pinned: a guard that imports a module from a writable directory, or reads one at
  run time, is not caught by it.

### H5. Per provider

- **API-model legs.** Hook entries go onto `AgentSpec.external_hooks` and are wired by the existing
  seam (`lionhub/src/lionhub/agent/factory.py::_wire_external_hooks`). Deny and ask rules refuse
  the submit: lionagi's tool loop has no executor for Claude Code permission-rule syntax, and this
  amendment does not invent a mapping.
- **claude_code legs.** Deny and ask rules are carried; hook entries refuse the submit. The rules join
  the leg's settings through the additive merge `claude_settings_argument` uses
  (`lionhub/src/lionhub/agent/child_sandbox.py::_merge` and `claude_settings_argument`: lists gain
  entries, a `sandbox` block and `disableAllHooks` are refused). With the child sandbox on, that
  merge produces the one `--settings` value; with it off, the merged value is the leg's own
  `settings` and is rendered as the one `--settings` flag
  (`lionhub/src/lionhub/providers/anthropic/claude_code.py::ClaudeCodeRequest.as_cmd_args`). Hook
  entries reach CLI legs when ADR-0134 is decided: that record designs the Claude hook render as one
  registry compiled at the spawn seam, and a second, per-leg render written ahead of it would fork
  it. Issue #4546 stays open for that part.
- **codex, gemini and every other CLI provider.** A snapshot that carries any hook entry, deny
  rule or ask rule refuses the submit until ADR-0134 gives the provider a renderer. Nothing is dropped silently.

The first two bullets have a consequence. Most Claude Code settings files hold both hooks and deny
rules, and until ADR-0134 such a file, carried whole, is accepted by no provider: an API-model leg
refuses its deny rules and a claude_code leg refuses its hooks. `hooks_from_carry` (H1) is the way
through. A caller that names only `deny` starts a claude_code leg with the file's deny and ask rules,
and one that names only `hooks` starts an API-model leg with its hooks; each result names the kind
left out.

### H6. Rule paths

A rule written for the parent must name, in the leg, the files it named for the parent. Claude Code's
documentation (https://code.claude.com/docs/en/permissions, the sections from "Read and Edit" through
"Special characters and ! negation", read 2026-11-23) gives four spellings for `Read` and `Edit`
rules: `//path` from the filesystem root, `~/path` from the home directory, `/path` relative to the
settings source, and `path` or `./path` relative to the current directory. A `/path` rule anchors at
the primary working directory in project and local settings, at `~/.claude` in user settings, and at
the file's own directory for a file passed with `--settings`. On depth it says: "Bare filenames follow
gitignore semantics and match at any depth, so `Read(.env)` and `Read(**/.env)` are equivalent";
"Deny and ask rules: `Read(secrets/**)` matches a directory named `secrets` at any depth under the
current directory"; and "`Edit(/src/**)` and `Edit(src/components/**)` match only at their anchored
location". A `!` pattern is a gitignore negation read relative to the current directory.

The submit renders each `Read` or `Edit` deny or ask rule as follows. `<dir>` stands for each of two
directories, the source project directory and the leg's working directory, so a rule rendered
"twice" appears once for each; `x` is the pattern with any leading `./` removed.

| Spelling in the source file | Rendered for the leg |
| --- | --- |
| `//x`, `~/x` | as written |
| `/x` in a project or local settings file | twice: `//<dir>/x` |
| `/x` in a user settings file | `~/.claude/x` |
| a relative pattern with two or more directory segments before its last part and no leading `./` (`src/components/**`) | twice: `//<dir>/x` |
| every other relative pattern: a bare name (`.env`, `*.env`), one directory segment (`secrets/**`, `src/**`), and any `./` pattern | twice: `//<dir>/**/x` |
| any `!` pattern | refused |

A `/x` rule is never left as written: in the settings value lionagi hands the child it would anchor
somewhere else. The source file is a project or local settings file when it is
`.claude/settings.json` or `.claude/settings.local.json` under a directory, which is then the source
project directory, and a user settings file when it is `~/.claude/settings.json`. A `/x` rule in any
other file refuses, and so does a relative pattern in a file that is not a project or local settings
file: the directory it was written against is not known at submit. A relative rule names the parent
tree's file and, in a leg's worktree, the leg's own copy. Both are files the rule's author meant to
deny, and a deny only narrows, so both are rendered. Where the documentation gives a shape any-depth
matching, or the shape is in doubt, the rule takes the any-depth form: a rule rendered deeper than
the parent applied it denies more, never less, while the anchored form of `Read(secrets/**)` would
let the leg read `vendor/secrets/x`, which the parent could not.

Each `<dir>` is pasted into the rule as written, so it must be an absolute path holding no character
the rule syntax reads as a pattern: `*`, `?`, `[`, `]`, `{`, `}`, `(`, `)` or a backslash. A rule
that would render with any other directory names something else in the leg, so it refuses at submit,
naming whether the source project directory or the leg's working directory was the cause and quoting
neither.

Rules for other tools:

- A rule carries as written only when it has no path anchor to lose: a bare tool name, a `*` form,
  and rules for `Bash`, `PowerShell`, `WebFetch`, MCP tools and `Agent`.
- A `Cd` rule carries when it is written `//x` or `~/x`. The documentation says "Path patterns share
  the `//`, `~/`, and `/` anchors from Read and Edit rules", so a `/x` or relative `Cd` rule would
  anchor somewhere else in the leg. It refuses, naming the `//` spelling.
- A rule for `Write`, `Glob`, `Grep`, `NotebookEdit` or `MultiEdit` with a path other than `*`
  refuses. Claude Code "accepts a rule with a path other than `*` for one of the tools below but
  doesn't match a read, search, or edit against it", so such a rule guards nothing in the parent
  either, and whoever wrote it believes a guard is attached. The refusal names the `Edit` spelling
  for `Write`, `NotebookEdit` and `MultiEdit`, and the `Read` spelling for `Glob` and `Grep`.
- A rule with a specifier for any other tool refuses, naming the tool.

The tests show that the rendered rule text reaches the child's settings. The implementation merges
with a probe record, made with the probe harness of #4750, that shows the child refuse a scripted
read or command under each rendered shape, beside a control with no rule: `//<dir>/x`,
`//<dir>/**/<name>`, `~/x`, one ask rule rendered as deny, and one `Bash` rule. A shape the record
does not show refused is refused at submit.

### H7. Tests the implementation carries

- A deny rule reaches a claude_code child's `--settings`, with the child sandbox on and with it off.
- An ask rule reaches the child's `--settings` as a deny rule and the result reports the count; an
  ask rule that H6 refuses refuses the submit.
- A relative deny rule, with a leg working directory different from the source file's directory,
  renders both absolute forms.
- A bare name (`.env`) renders `//<dir>/**/.env` for both directories.
- `secrets/**` and `./secrets/**` render the any-depth form for both directories, and
  `src/components/**` the anchored form. A `!` pattern refuses, and so does a relative pattern in a
  file that is not a project or local settings file.
- `Cd(//x)` and `Cd(~/x)` carry as written, and `Cd(/x)` and `Cd(x)` refuse. `Write(src/x)` refuses
  naming the `Edit` spelling, and `Grep(src/x)` naming the `Read` spelling. A `Bash` rule, a
  `WebFetch` rule and a bare tool name carry as written.
- A file holding both hooks and deny rules, submitted with `hooks_from_carry` naming only `deny`,
  starts a claude_code leg with the deny rules in its settings, and the result names `hooks` as left
  out at the caller's request. The same file with the default refuses.
- A rejected hook entry refuses the submit, naming event and index and no content.
- An untrusted hook command refuses, and the same file with that hook removed starts.
- A hook program inside the leg's working directory refuses, and so does a relative argument naming
  an existing file there.
- An API-model leg with deny rules refuses; a claude_code leg with a hook entry refuses; a codex leg
  with any entry refuses.
- An unknown top-level key is counted and not named; `permissions.allow`, `env` and `sandbox` are
  absent from the child's settings and named in the result.
- Each H2 rule refuses on its own fixture (a relative path, a link as the last component, a FIFO, a
  file one byte over the cap, `NaN`, a repeated name), and no refusal carries bytes from the file.
- A copy changed between submit and start refuses, and an edit to the original after submit does not
  reach the leg.
- `li hooks trust --from` records trust for a file that was never imported, and `hooks trust` stays
  unreachable from the MCP server.

## Amendment 2 (2026-11-24): a profile can require that its leg's declared hooks run

**Status**: Accepted.

Issue #4721 asks for `require_hooks: true` "to refuse the job before spawn if a declared hook is
untrusted". `CodexCodeRequest.require_hooks` already refuses at spawn
(`lionhub/src/lionhub/providers/openai/codex.py::_refuse_hooks_that_will_not_run`), but no job
surface sets it. This amendment adds the profile key and a check at submit. It adds to D7 and
Amendment 1 and replaces nothing in them.

### R1. Surface

An agent profile gains `require_hooks`, true or false, absent meaning false. A value that is not a
boolean warns and is read as true, as `contain_account_integrations` and `contain_user_settings` are
read (`lionhub/src/lionhub/orchestration/spawn.py`). The key is carried to the leg's request wherever
the profile is used: `li agent -a`, `agent.submit`, and a flow, fanout or play worker. `li agent`
gains no flag, and `agent.submit` gains no argument: the key belongs to the profile.

### R2. Where it is met, where it is checked

The key asks that the hooks declared for the leg will run. On codex these are the hooks of the codex
home's `hooks.json` and of the `[hooks]` table of its `config.toml`. On an API-model leg they are
lionagi's own hooks. On every other provider lionagi sees no hooks, and the key refuses.

- **codex.** Codex runs a hook only once its `[hooks.state]` entry under the declaring home records
  the hook's current hash. The key is carried as `require_hooks=True` on the request. The answer at
  submit and at spawn comes from one function over the same three inputs: the codex home the run
  will read, the hook state the run's command line writes, and whether the launch reads the user
  config. That function is `_refuse_hooks_that_will_not_run`, which takes the hook state from the
  command-line layer and leaves out the `[hooks]` table of the config when the launch ignores the
  user config. A launch that ignores the user config while that table declares hooks is refused
  earlier, whatever `require_hooks` says (`lionhub/src/lionhub/providers/openai/codex.py::_ignored_user_config_carry`).
  `lionhub/src/lionhub/providers/openai/codex.py::check_require_hooks` runs those two checks on a request, in the launch's order, without
  starting codex. `agent.submit` builds the leg's model with the builder `li agent` uses for a new
  branch (`lionhub/src/lionhub/orchestration/spawn.py::build_chat_model`), in the codex home the run
  resolves, and calls `check_require_hooks` on the request that model makes, before it writes the job
  record. Whether that request ignores the user config is decided by the predicate the launch uses
  (`lionhub/src/lionhub/agent/factory.py::forwarded_set_ignores_user_config`, reached through
  `lionhub/src/lionhub/orchestration/spawn.py::chat_model_ignores_user_config`), over the MCP set the run will resolve: the submit
  resolves it with the run's own call (`lionhub/src/lionhub/orchestration/mcp_config.py::resolve_spawn_mcp_servers`) over
  what the run's command line hands it, which is the named config, `--no-mcp-config`, or the snapshot
  the submission wrote. The `li agent` builder passes no server allowlist, so on `agent.submit` the
  flag never depends on one. The home is
  the one the run resolves, in the order `li agent` reads it (`serve/cli/agent.py`, through
  `resolve_leg_account`): the submit's `account` argument, else the profile's `account`, else the
  profile's `codex_home`, else the server's environment. The submit is refused naming each hook and
  its status. The spawn check stays, because trust can change between submit and spawn, and because
  the other surfaces in R1 reach the leg without `agent.submit`.
- **API-model legs.** On the surfaces in R1 an API-model leg runs none of the lionagi hooks the
  settings or a profile declare. Each run path creates its agent with `load_settings=False`
  (`serve/cli/agent.py`,
  `serve/cli/orchestrate/_orchestration.py` twice, `serve/cli/orchestrate/fanout.py`,
  `orchestration/engines/engine.py`, `orchestration/patterns.py`, and the sub-agent of
  `tools/coding.py`), so no `hooks_external` or `hooks` entry of the settings reaches the leg. No
  launch path applies a profile's hooks assembly either: Studio saves one on a profile
  (`apps/studio/backend/src/lionagi_studio/services/agents.py::_validate_hooks_key`), and the Studio
  Operator applies only its own assembly, read from `LIONAGI_HOME/operator_hooks.json`
  (`lionagi_studio/services/operator_hooks.py`, `lionagi_studio/operator/engine.py`). The warning
  `li agent` prints for a profile with a hooks assembly said Operator turns apply it; it is corrected
  in the same change. A hook declared for such a leg therefore does not run, whether D7 would trust
  it or not. The key refuses, at submit and at spawn, when `~/.lionagi/settings.yaml` declares a
  `hooks_external` or `hooks` entry or the profile declares a hooks assembly, naming each and saying
  that a CLI-spawned API-model leg applies no lionagi hooks from the settings or a profile. With
  none declared, the key is met. The hook entries a `hooks_from` file carries are the exception,
  and the bullet on that file below says how the key counts them.
- **claude_code, gemini and every other CLI provider.** lionagi reads none of their hook rules (R3),
  so it cannot say whether a declared hook will run. A profile with `require_hooks: true` on such a
  provider refuses at submit and at spawn, naming the provider and saying the key is checked for
  codex and API-model legs only. For claude_code this holds until ADR-0134 gives lionagi a hooks
  render for Claude legs, as Amendment 1 H5 holds hook entries for a claude_code leg.
- **A hooks file named at submit (Amendment 1).** Its hook entries are hooks declared for the leg,
  and the key counts them (R3). An API-model leg runs them, each only once it has passed Amendment
  1 H4's trust and writable-directory checks
  (`lionhub/src/lionhub/hooks/hooks_from.py::hook_command_refusals`); no other leg runs them, and H5
  refuses them there. Its deny and ask rules are Claude Code permission rules, applied by a
  claude_code leg only (`lionhub/src/lionhub/hooks/hooks_from.py::carry_refusal`). The file's
  refusals are raised before the key's, at submit and at the leg's start, and the key's check is
  handed each carried hook entry by its place in the file (the `carried` argument of
  `lionhub/src/lionhub/orchestration/spawn.py::refuse_require_hooks`). A leg with the key and a
  `hooks_from` file gets:
  - on codex, H5's refusal when the file carries hook entries or deny or ask rules; a file that
    carries neither leaves the key's codex answer as it was;
  - on an API model, H5's refusal when the file carries deny or ask rules, and H4's when a hook
    entry is untrusted or its program, or a file it names, lies where the leg can write. Otherwise
    the file's hook entries run, so they meet the key, and the key's answer is the one it gives
    without the file, read from the settings and the profile. When that answer is a refusal, its
    text also names each carried hook entry as one that runs;
  - on claude_code, H5's refusal when the file carries hook entries; a file that carries only deny
    and ask rules passes H5, and the key then refuses, naming claude_code.

  Were a carried hook entry to reach a CLI leg past H5, the key would refuse it there too, naming
  it.

### R3. Limits

- On codex, hooks in project layers, plugins and managed configuration are not checked, as the
  request field already says.
- lionagi does not read Claude Code's or gemini's settings, so on those providers it cannot see
  whether a hook is declared, disabled or trusted. That is why R2 refuses there rather than
  accepting.
- Applying lionagi's hooks to a CLI-spawned API-model leg is outside this amendment. When a later
  change applies them, the API arm of R2 becomes D7's own check: the key is met when
  `lionhub/src/lionhub/hooks/external.py::_trust_status` trusts every imported or plugin entry the
  leg carries. A `hooks_from` file's hook entries already run on an API-model leg (Amendment 1
  H4, H5): they are hooks declared for that leg, which the key counts and the refusal text of
  `lionhub/src/lionhub/orchestration/spawn.py::refuse_require_hooks` describes (R2).
- A flow, fanout or play does not pass through `agent.submit`'s check for each worker. Its workers
  are refused at spawn.
- An `agent.submit` that resumes or continues a branch takes its model from that branch, which the
  server does not read, so the submit is accepted and the resumed run is checked at spawn. With the
  hooks, their trust and the settings unchanged between submit and spawn, this is the only case
  where the submit accepts and the spawn refuses; everywhere else the submit gives the spawn's
  answer.
- The requirement stays with the branch. When `li agent` launches a branch under a profile with the
  key, it records the key in the branch's metadata, and a resume or continue is checked when that
  record or the profile the resume names sets it, whatever profile the resume names, or none. A
  resumed codex request is given `require_hooks` again; any other resumed leg gets R2's answer for
  its provider, with an API-model leg's declared hooks read at the resume (the settings, and the
  profile the resume names).
- A refusal at spawn is raised once the run is allocated and before its first turn, so no provider
  process is started. The job ends `failed`; the run records the cause class
  `RequireHooksRefusedError` with the refusal's text, and the job record's `reason_detail`, read
  through `job.status`, and the terminal notice carry that text.
- The key is not a 1.0 condition. A profile without it behaves as in 0.x.

### R4. Tests the implementation carries

- A codex profile with the key and an untrusted hook in the account home refuses the submit before
  any job record exists, naming the hook. The same profile with the hook trusted is accepted.
- The home checked at submit is the named account's home, not the server's, when both are set and
  differ. With no account named, it is the profile's `codex_home`.
- A codex profile whose launch ignores the user config gets the same answer at submit and at spawn,
  for a `[hooks]` table that declares hooks and for one that declares none.
- An API-model profile with the key refuses at submit and at spawn when `~/.lionagi/settings.yaml`
  declares a `hooks_external` entry (trusted and untrusted both), and when the profile declares a
  hooks assembly. With neither declared, it is accepted.
- A claude_code profile with the key refuses at submit, naming claude_code. A gemini profile with
  the key refuses at submit, naming gemini.
- A profile whose key is the string "yes" warns and is read as true.
- A profile with the key and a `hooks_from` file, each refused before any job record: on codex,
  with a trusted home, a file with hook entries and a file with deny rules are refused by H5, and a
  file carrying neither leaves the home's answer (an untrusted hook refuses, a trusted one is
  accepted); on an API model, a file with an untrusted hook entry is refused by H4, a file of
  trusted hook entries is accepted, and with a hook also declared in the settings the key refuses,
  naming the settings hook as one that does not run and the carried entry as one that does; on
  claude_code, a file of deny rules alone is refused by the key, naming
  claude_code, and a file with hook entries is refused by H5.
- `li agent -a` with the key on codex refuses at spawn (the existing request check is reached).
- A run refused at spawn ends failed with the refusal's class and text recorded, and takes no turn;
  `job.status` and the notice carry the text as `reason_detail`.
- A branch launched under the key and resumed with no profile is refused at spawn when a declared
  hook cannot run, and the same resume of a branch launched without the key runs. A resumed codex
  branch launched under the key carries `require_hooks` on its request.
- The user-config flag on the request the submit check builds equals the flag on the request
  `li agent` builds from the spawned command line, for a profile with `mcp: none`, a caller's
  `no_mcp_config`, a named config that lists no servers, a snapshot every server was excluded from, a
  snapshot with a server, and no config found.

## Amendment 3 (2026-12-03): lionagi dispatches the hooks of an outside session

**Status**: Accepted (2026-12-03).

**Goal.** Hooks, skills and plugins installed for a harness are scheduled through one lionagi
dispatcher, and the harness's own configuration stays where it is. This amendment covers hooks. It
does not move harness content into this repository.

Issue #5289 asks for the hook dispatch. A Claude Code or Codex session names `li hooks run <event>` as
its one hook command for an event. lionagi loads the `hooks_external` entries registered for that
event, runs them, and answers the harness for all of them. The entries point at commands that stay
wherever their owner keeps them. D1 to D7 cover lionagi running hooks for the agents it starts. This
amendment adds the reverse direction over the same registry, and leaves the first direction as it
was except for the `direction` key of P2.

It changes neither H5 nor R2. A CLI leg whose own harness settings name the dispatcher runs it as any
outside session does, lionagi still renders no hooks into a leg, and `require_hooks` on `claude_code`
still refuses as R2 says.

### P1. Surface

`li hooks run <event> --harness claude|codex [--cwd DIR] [--deadline SECONDS]`, in the `li hooks`
group.

- It reads one JSON envelope on stdin, in the harness's own shape, and writes its answer on stdout.
- The project directory is the envelope's `cwd`; `--cwd` overrides it.
- Entries come from the global and project `.lionagi/settings.yaml` of that directory, through the
  existing loader and merge (D6), with the project layer admitted by P3.
- Every event the harness sends is accepted, including `Stop`, `SubagentStop`, `PreToolUse`,
  `PostToolUse`, `PreCompact`, `Notification` and `SessionEnd`. D2 refuses the events lionagi's own
  runtime cannot map. A pass-through maps nothing, so that refusal does not apply in this
  direction.
- D2's table ignores `SessionStart` `additionalContext`. That holds for lionagi's own agents; in
  this direction the dispatcher relays it (P6).
- The dispatcher persists nothing from an envelope except the SHA-256 of the session id and the
  window record of P7. It writes no envelope content to stderr or to any log. A failure line names
  the entry (its event, its matcher and the file name of its program) and the reason only. A
  settings file whose `hooks_external` entries cannot be parsed is named by the error's kind and
  its line and column or `hooks_external` key, never by the error's text, which quotes the value.

### P2. Direction

An entry may carry `direction: agent`, `harness` or `both`; absent means `both`. The agent loader
skips `harness` entries, and the dispatcher skips `agent` entries. An entry for an event lionagi's
own runtime has no seam for still fails agent config load (D2) unless it declares
`direction: harness`, so the skip is declared and never silent. A `both` entry on `PreToolUse` sees
the harness's tool names in this direction (`Bash`, `Read`) and lionagi's registered names in the
other (Dv1-2).

### P3. The project layer in this direction

The harness's hook command is registered once in the user's settings, so it runs in every directory
a session opens, a repository cloned from elsewhere included. In this direction the project
`.lionagi/settings.yaml` contributes entries only when a trust record names its resolved path and the
SHA-256 of its content. A person makes that record at the command line with
`li hooks trust --project [--cwd DIR]`, the same step as D7 and refused wherever D7's step is
(ADR-0088 Amendment 2). It is kept in the user settings under `trusted_hook_settings`.

- Without a matching record the whole project layer is left out and named once on stderr. None of
  its entries runs and none of its `on_failure` values is read, so a foreign repository can neither
  run code nor block a session.
- An edit to the file changes its digest and leaves the layer out until it is trusted again.
- The record covers the settings file only. A program that a hand-written project entry (one
  without `source`) names is not pinned, so it can change without the record noticing; `li hooks
  trust --project` lists those programs and says so before it asks. Pinning them is out of this
  amendment's scope.
- Global entries are unchanged, and D7 holds in this direction too. An imported entry that is
  untrusted, or whose executable changed since its approval, does not run, whatever its
  `on_failure`. On `PreToolUse` and `UserPromptSubmit` it is a refusal naming the command and
  `li hooks trust`; on other events it is skipped and named on stderr. This keeps an edited guard
  from going quiet. The imported entries of a trusted project layer are held to the same rule.
- The agent direction reads the project layer as before.

### P4. Running entries

- Entries for the event run in merge order, global then project, one at a time (D4).
- Each runs through the D4 adapter: argv only, its own process group, its timeout, and D7 trust with
  the private-copy exec. An untrusted entry does not run (P3).
- A matcher is tested against the event's subject: `tool_name` for tool events, `source` for
  `SessionStart`, `trigger` for `PreCompact`. On other events the matcher is not read.
- Each entry receives the envelope bytes as they arrived. Once an entry returns `updatedInput`, later
  entries receive the envelope with `tool_input` replaced by it and every other field unchanged
  (D4's serial rule).
- Each entry's environment adds `LIONAGI_HOOK_HARNESS` (`claude` or `codex`),
  `LIONAGI_HOOK_WINDOW` and `LIONAGI_HOOK_FIRST_IN_WINDOW` (P7), and `LIONAGI_HOOKS_DISPATCHING` set
  to the SHA-256 of the dispatched envelope's session id, or to `no-session` when that envelope has
  none.
- A dispatch started with that mark reads its envelope first. When the envelope's session id hashes
  to the mark, it is the dispatcher inside its own dispatch: it runs no entry and exits 0 with no
  output and one line on stderr. When the session id differs, or the envelope has none under a
  digest mark, it dispatches normally, so a harness session started from an entry keeps its own
  guards. Under `no-session` an envelope with no session id either cannot be told from the dispatch
  that started it: that is the dispatcher's own failure (P5), so no entry runs, the chain ends there
  and the answer says why. An envelope that is not JSON follows P5 whatever the mark says. A harness settings file names `li hooks run` as
  its hook command, so a registry imported from it could name the dispatcher among its own entries;
  the mark ends that at the first level. `li hooks import` also rejects an entry whose command is
  `li hooks run`, with that reason.

### P5. Failure

- An entry fails when it exits non-zero other than 2, times out, or prints more than the 1 MiB that
  is read of its stdout. `on_failure` governs these run failures only; an untrusted entry is
  answered by P3.
- An entry declares `on_failure: allow` or `block`; absent means `allow`. Under `block` the failure
  is a refusal by that entry, with the failure as its reason. Under `allow` the entry is skipped, the
  failure is named on stderr, and the next entry runs. `on_failure` is read in this direction only;
  lionagi's own runtime keeps Dv1-4. Named divergence Dv3-1.
- `--deadline` bounds the whole dispatch, 50 seconds by default, and is set below the harness's own
  timeout for the command. A running entry's timeout is cut to the time left. Once the deadline has
  passed no further entry starts, and an entry not started is a failure under its own `on_failure`:
  with `allow` it is skipped and named, with `block` it is a refusal. The deadline is never a way
  past a guard that declares `block`.
- The dispatcher's own failure (settings it cannot read, a registry that does not parse, an envelope
  that is not JSON, bad arguments) answers deny with the reason on `PreToolUse`, and on every other
  event exits 1 with the reason on stderr, never 2. Arguments are parsed in the command's own
  branch, so an argument error never reaches argparse's exit 2.
- `LIONAGI_HOOKS_DISPATCH_FAIL_OPEN=1` changes only that `PreToolUse` deny: with it set, the failure
  answers no decision (exit 0, the reason on stderr), never an allow, so the harness's own permission
  flow still applies. It admits no untrusted entry and is not a D7 bypass.
- On `PreToolUse` the dispatcher exits 0 or 2 and nothing else, once its own code has loaded.
- Before its code runs (no interpreter, a broken install) the dispatcher cannot answer, and both
  harnesses admit a tool call whose hook exits anything but 2. Named divergence Dv3-2. The command a
  harness registers for `PreToolUse` therefore carries a shell fallback that turns every exit other
  than 0 into 2:

  ```sh
  li hooks run PreToolUse --harness claude || exit 2
  ```

  With the exit contract above, the fallback changes only the cases where the dispatcher never ran
  (a missing program exits 127). The hooks guide gives this form for both harnesses.

### P6. Answers

Entry output is read with the harness's own rules. An entry that exits 2 refuses, with its stderr as
the reason. Plain stdout that is not JSON is accepted on every event. A decision value outside D1's
vocabulary is a refusal naming the value (D1). On `PreToolUse` that includes a `permissionDecision`
other than `allow`, `deny` or `ask`, refused as D5 refuses it.

D5 turns `ask` into deny because lionagi's own runtime has nobody to ask. In this direction the
harness owns the prompt, so `ask` is relayed to it. Named divergence Dv3-4: D5 does not cover this
direction.

- The first refusal (exit 2, `decision: "block"`, `permissionDecision: "deny"`) or
  `continue: false` ends the chain, and later entries do not run. An exit-2 refusal is relayed as
  exit 2 with that stderr, so each event keeps the harness's meaning of exit 2. A JSON refusal or
  `continue: false` is relayed as that entry's JSON, with its reason.
- On `PreToolUse` the order is deny, then `ask`, then `allow`, then no opinion. `allow` is answered
  only when some entry said allow and none said ask, and the answer carries the last `updatedInput`.
- `additionalContext`, and plain stdout from an entry on `SessionStart` or `UserPromptSubmit`, are
  joined in entry order up to 256 KiB in all. Past that, whole contributions are dropped from the
  end and a last line names the entries dropped. Plain stdout on other events is not relayed.
- `systemMessage` is joined in entry order. `suppressOutput` is true when any entry set it.
- On `Stop` and `SubagentStop` the envelope's `stop_hook_active` reaches each entry unchanged. The
  dispatcher adds no loop guard of its own; an entry that must not block twice reads that field.
- `--harness` selects the answer's shape where the two harnesses differ. The D1 conformance
  fixtures record each difference per event.

**PreToolUse observations.** Ending the entry chain determines which answer `li` relays.
The harness decides whether to run the tool. Each row records a command observed on the
specified build. The control without a hook ran the original command.

| Harness | Reply | Observed effect |
| --- | --- | --- |
| Codex CLI 0.177.1 | `permissionDecision: deny` | The command was blocked. |
| Codex CLI 0.177.1 | `permissionDecision: ask` | The original command ran. |
| Codex CLI 0.177.1 | `continue: false` | The original command ran. |
| Codex CLI 0.177.1 | `permissionDecision: allow` with `updatedInput` | Only the replacement command ran. |

The CLI process exited successfully in every case on Codex CLI 0.177.1. The command's
effect distinguished the outcomes. Other versions require their own checks.

### P7. Once per context window

- Windows are counted per session id. The first envelope seen for a session opens window 0, and
  each `SessionStart` whose `source` is `compact` or `clear` opens the next. A Codex `SessionStart`
  without `source` opens a new window. Named divergence Dv3-3.
- `LIONAGI_HOOK_WINDOW` is the window's index. `LIONAGI_HOOK_FIRST_IN_WINDOW` is `1` on the first
  run of an entry in that window for that event, and `0` after; an entry is keyed by its event,
  matcher, argv and `source`. The claim is taken under the lock before the entry runs and withdrawn
  when the entry fails, so a failed delivery is tried again on the next envelope.
- The record is one file per session under `hook_sessions/` in the lionagi home (`LIONAGI_HOME`,
  else `~/.lionagi`), named by the SHA-256 of the session id. It is written by temp file and rename,
  under an exclusive lock on a sibling lock file. The lock is held to read and claim, never while an
  entry runs, so concurrent `PreToolUse` dispatches do not wait on each other.
- Files untouched for 14 days are removed by a later run, at most once an hour. The state database
  is not changed.
- The record never costs a refusal or a tool call. When it cannot be read or written (a home the
  caller cannot write, a lock that cannot be taken), entries still run, the fault is named once on
  stderr, `LIONAGI_HOOK_FIRST_IN_WINDOW` is `1` and `LIONAGI_HOOK_WINDOW` is empty, so a delivery is
  repeated rather than dropped. That is not the dispatcher's own failure in P5's sense.

### P8. Out of scope

Refusal rules read from the settings (issue #5290) are added to this command separately.

### P9. Tests the implementation carries

- Fixture envelopes for both harnesses, per event, reach an entry byte for byte. After an
  `updatedInput`, the next entry's envelope differs in `tool_input` only.
- Two entries on one event merge in order, and a deny from the second wins. An exit-2 refusal is
  relayed as exit 2 with its stderr.
- An untrusted imported global entry with `on_failure: allow` refuses on `PreToolUse` and
  `UserPromptSubmit`, naming the command and `li hooks trust`, and on `PostToolUse` is skipped and
  named, also under `block`.
- An entry that starts the dispatcher for its own session gets an answer of nothing: exit 0, no
  output, one line on stderr. A nested run with a different session id runs its entry and relays a
  deny on `PreToolUse`. With no session id in the outer envelope or the nested one, the nested run
  answers its own failure and the entry runs once. `li hooks import` rejects an entry whose command
  is `li hooks run`.
- With a lionagi home the caller cannot write, a `PreToolUse` entry runs as the first in its window
  and its deny is relayed.
- A crashing entry with `on_failure: block` blocks, and with `allow` does not.
- The deadline on `PreToolUse`: an entry not started is skipped and named under `allow`, and refuses
  under `block`.
- No `PreToolUse` path exits anything but 0 or 2, the dispatcher's own failures included. With the
  fail-open variable set, its own failure answers no decision. On `Stop` its own failure exits 1,
  and an argument error exits 1 on every event but `PreToolUse`.
- A `Stop` entry without `direction: harness` fails `li agent` config load. With it, the load
  succeeds and the agent does not run the entry.
- An untrusted project layer is left out and named once: none of its entries runs, and a `block`
  among them blocks nothing. After `li hooks trust --project` it runs, and an edit to the file leaves
  it out again. `li hooks trust --project` is refused wherever D7's trust step is.
- `stop_hook_active` reaches a `Stop` entry unchanged.
- A marker string placed in the prompt field appears in no file under the lionagi home and not on
  stderr, for an allowed run and for a failing one.
- The window flag is first, then not first, first again after a `compact` `SessionStart`, and first
  again after the entry failed. Two concurrent runs for one session claim once.

### Proposed amendment to P3 and P6 — imported guards on PermissionRequest

**Status: Proposed.** Apply this only to the harness direction. Keep the admission of the
project layer ahead of all decisions. A project layer with no matching approval contributes
nothing, including no refusal. A command in a layer that was admitted is a different case.

On `PermissionRequest`, an imported command selected by the matcher whose D7 approval is
missing or stale refuses the request. Apply the same rule if the dispatch deadline left the
command unstarted. Never execute that command. Ignore its `on_failure` and the dispatcher's
fail-open setting. Discard earlier allows and stop before any later entry.

Return exit 0 and one JSON object with `hookSpecificOutput.hookEventName` set to
`PermissionRequest` and `hookSpecificOutput.decision` set to an object with `behavior`
equal to `deny` and a `message`. The message names the entry as P1 permits and tells the
user to run `li hooks trust`. Never include the command's arguments, envelope or file
contents. Both the
[Claude Code](https://code.claude.com/docs/en/hooks#permissionrequest-decision-control)
and [Codex](https://learn.chatgpt.com/docs/hooks#permissionrequest) references describe
this decision form. Claude Code does not treat exit 2 as a decision on this event.

Keep P3's existing answers on every other event. Leave the agent direction and the
dispatcher's own P5 failures unchanged. This changes the previous skip and diagnostic for
an unapproved imported guard on `PermissionRequest`. Document the change at release.

**Acceptance.** For both harnesses, exercise missing approval, changed executable and a
missed deadline under both failure policies and both fail-open settings. Check the exit,
exact answer, absence of sensitive markers and lack of execution. Cover a global guard and
an admitted project guard, an unmatched guard and an unapproved project layer, earlier
allow and later allow. Keep an advisory event as a skip control. Verify a blocked request
on each named CLI version before documenting that version's effect.

### Proposed amendment to P4 and P6 — PermissionRequest answers

**Status: Proposed.** The following rules apply only to `PermissionRequest` in the harness
direction. Keep the current interpretation of `PreToolUse` and every other event. Read a
permission decision only from `hookSpecificOutput.decision` on `PermissionRequest`.
Build the reply with `hookEventName` equal to `PermissionRequest`. A missing decision is
no opinion. A present decision must be an object with `behavior` equal to `allow` or `deny`.

| Harness | Allowed fields beside `behavior` on allow | Allowed fields beside `behavior` on deny |
| --- | --- | --- |
| [Claude Code](https://code.claude.com/docs/en/hooks#permissionrequest-decision-control) | `updatedInput` object, `updatedPermissions` array of permission updates | `message` string, `interrupt` boolean |
| [Codex](https://learn.chatgpt.com/docs/hooks#permissionrequest) | None | `message` string |

The first deny ends the chain. Return its permitted fields only. Discard all earlier
allows and their edits. An invalid optional deny field is left out and the deny stands.
Do not echo an unrecognized field, the raw decision, or the offending value in a diagnostic.

A malformed decision, a conflicting event name, a field on an allow outside its row or an
invalid change on an allow ends the chain with a deny and a fixed diagnostic naming the
entry under P1. Dropping a condition from an allow could grant the original request. In
particular, never translate a Codex input rewrite into an unconditional grant. On Claude
Code validate each permission update against the documented operation, destination and
operation-specific fields before forwarding the array intact. An unrecognized update is
invalid. The dispatcher does not apply these permission changes itself.

Disallow the PreToolUse-only `permissionDecision` field as a source of permission on
this event. A misplaced denial must never result in an allow. When that field is present,
stop with a deny and explain the invalid event shape.

If there is no denial and at least one allow, return allow. On Claude Code each valid
`updatedInput` replaces the entire tool input seen by subsequent entries, including when
the replacement is empty. Keep the last explicit replacement in the final answer even
when a later allow omits it. Preserve `updatedPermissions` only from the final allowing
entry. Never combine grants from separate entries. With no decision omit the decision
field and leave approval to the harness.

A refusal generated by the dispatcher for an entry on this event, including an invalid
decision or an `on_failure: block` failure, uses the same JSON deny shape and exit 0.
When an entry exits 2 or sends `decision: block` or `continue: false` on this event,
stop and return a JSON deny as well, even if the entry also supplied an allow. Keep a
valid deny message if present, otherwise use a fixed reason. This is an explicit
exception to the general relay rule. P5 still governs the dispatcher's own failures.

**Acceptance.** Check the reply object and effects on later entries for both harnesses.
Cover allow then deny, an absent decision, two edits, an empty edit, omission after an
edit, updates present on only the first allow, valid and invalid permission updates,
invalid optional deny fields, extra keys, an unsupported allow field, mismatched event,
malformed behavior, conflicting replies, exit 2 and a blocked failure. The original
request must never receive a plain allow after a refused edit. Verify that a nested
permission decision on a different event cannot stop that event's chain. Record the
harness version separately for each live outcome.

### Proposed amendment to P3 — bind the project files named by hand-written commands

**Status: Proposed.** This replaces the settings-only limitation in P3 for project entries
without `source` that the harness reader can run. Leave global entries, D7 approvals and
the agent direction unchanged.

A project writer can change a file even after admission. A hand-written command may use
a covered file only through the same private copy whose completed bytes matched approval.
If the dispatcher cannot do this for every covered input, leave the entire project layer
out before its first entry. Never fall back to a project path or a fresh executable lookup.

Use one checked read of the project settings file for the digest, preview and record. At
approval, identify the project by the directory containing the discovered `.lionagi` directory.
Resolve commands using the dispatch working directory and executable lookup rules. For each
eligible entry identify the executable and each complete non-option argument naming a regular
file relative to that working directory or by absolute path. Cover each such project file,
including those reached through a link. For a link in the project pointing outside it, show
both the link and its destination. External file contents remain outside the project digest
check. Use the approved resolved external path directly when lookup passes through the project.
Require new approval if the resolution changes.

Before approving an entry, resolve any leading `env` or version launcher to identify the
interpreter and its arguments. Withhold approval if the resulting argv selects inline code
or a module by name in any of these forms. This is a closed list.

- `python` or `python3` with `-c` or `-m`
- `sh`, `bash` or `zsh` with `-c`
- `node` with `-e` or `-p`

Recognize each listed flag in all equivalent spellings the interpreter accepts, including
long aliases, combined short options and flags with attached values.

Apply the same check to additional code selected by an option. Keep the interpreter
list closed. For each listed interpreter, parse its effective options using the selected
version's rules at approval and again at dispatch. Include options introduced by
`env` or a version launcher, even through nested launchers, argument splitting,
configuration files or environment assignments in the command. Resolve the working
directory and the actual interpreter. Do this without running project code.

Withhold approval if an option can load code whose exact input and use the dispatcher
cannot bind. This includes preload modules, loaders, startup files, snapshots and options
that supply further options. Also withhold approval when an option takes code from
standard input. Covering the main script alone is insufficient. Merely
hashing an option value or copying a file while the interpreter still resolves the
original name cannot satisfy the rule. Use the same resolved-path and private-copy
rules as for other covered files. If resolving option semantics, locating every input
or substituting an approved path is ambiguous, withhold approval. At dispatch, a
failed check excludes the entire project layer before its first entry. Preserve the
unconditional refusals for inline code and named modules above.

Stop interpreting options where that interpreter stops. A script argument with the
same text as an interpreter option is still a script argument. File arguments remain
subject to the existing file checks.

At approval and again at dispatch, check the hook's effective environment after
launcher and command changes. Treat inherited `NODE_OPTIONS`, `PYTHON_PRESITE`,
`PYTHONPATH`, `PYTHONUSERBASE`, `PYTHONHOME`, `BASH_ENV`, `ENV` and `ZDOTDIR` like
command assignments wherever the interpreter uses them to select startup code
in the project, including through a link. Withhold approval on ambiguous resolution
or an input that cannot be bound. A failed dispatch check excludes the entire
project layer. The ambient exclusion covers only inputs resolved outside the
project. Later program imports remain outside this check.

For Python, follow [path initialization](https://docs.python.org/3/library/sys_path_init.html)
through [site processing](https://docs.python.org/3/library/site.html) for the selected
build and mode. Include each effective search path component, user site and library
prefix. Resolve relative components against the interpreter's working directory.
A directory name alone cannot bind the startup code selected through it. If the
dispatcher cannot ensure that only approved project inputs can run during startup,
withhold approval. Preserve existing hook environments where these checks succeed.
Forcing [isolated mode](https://docs.python.org/3/using/cmdline.html#cmdoption-I)
would also disable user site packages and environment search paths that approved
hooks may depend on.

The `-l`, `-i` and `--login` rows below withhold approval because the command requests
a startup file, while inherited variables follow the effective-environment rule.

Extend `trusted_hook_settings` with a versioned file list on the existing record. Each
item contains the command hash, argument position (zero for the executable), resolved
project-relative file name and SHA-256 of the opened regular file. For external destinations
reached through the project, keep a separate list in the user's private trust store. Record
the command hash, argument position and resolved absolute destination path. Do not hash the
external file's contents. Sort and deduplicate identical items. An empty checked list is explicit.
Store no envelope, other arguments or file contents. Keep D7's trust-step refusal before any read.

Show the covered files, path substitutions, limits and cost of copying and hashing before
confirmation. A bound script runs from its private copy. It can see a different `__file__`.
Imports that depend on siblings beside the original script fail closed. Never retry from
the project or add the original directory to the import path. A virtual environment can
depend on its interpreter link. Only approve inputs that can be used at the substituted
paths. Do not silently redirect a write target. If a required file is missing, ambiguous
or depends on its original path, withhold approval. Confirm against a fresh checked read.
Refuse if the settings, files or resolutions changed during the prompt.

At dispatch, first check the settings path and digest as P3 requires. Only then parse those
same bytes and recompute the complete list for the current working directory. Before use,
compare each freshly resolved external destination path with the recorded path. A different
path, even with identical bytes, excludes the layer until renewed approval. Before admitting
any project entry, open the covered regular files under the ordinary checks and copy them into
private storage outside the project as in D7. Hash each completed copy and compare the whole
list to the approval. Keep each verified copy alive through its last use. Substitute its
absolute path at the recorded argv position, including for a script passed to an interpreter.
Bind the executable separately. For a project executable, pass the verified private copy
as the executable to process creation (`GroupLaunch(..., executable=...)`) and require the
launcher to execute that copy. Changing `argv[0]` alone is insufficient. For an external
program, use its resolved executable path. Keep the working directory, remaining arguments
and P4 order. Remove the copies on every exit, including partial preparation, a refusal,
timeout or cancellation.

Leave the whole layer out on a new, missing, moved, unreadable, changed or non-regular file,
a resolution change, or any failure to bind the inputs. Report the first affected file in
settings order, then argument order. Write one line to stderr. Use its JSON-quoted
project-relative name from the approval or the verified settings. Escape control characters and
omit absolute paths, external targets, other arguments and envelope data. For a failed
binding of `hooks/check.py` the exact line ends with one newline.

```text
lionagi hooks: could not bind "hooks/check.py". Project hooks skipped. Review with `li hooks trust --project`.
```

The layer's failure rules do not apply. Global entries continue. Never update the record
automatically. A legacy settings-only approval still admits a layer with no eligible
hand-written entries. Otherwise require a fresh `li hooks trust --project` and explain the upgrade
once.

The private storage and trusted external tools must be outside the project writer's control.
This check binds only the named inputs above. A program outside the closed list can
still load project code indirectly, including through an option value, a dynamic import
or another program. That code remains outside the file check.

**Observed compatibility.** Static inspection at fixed commits. Count each configured command
once and inspect the named script, with the project variable replaced by its root for the
inventory only. The two external projects supply real command shapes for comparison. These
registrations do not imply LionAGI import, execution or measured failures.

| Tracked configuration | Commands | Direct dependencies on the script's location | Other observations |
| --- | ---: | --- | --- |
| [LionAGI at c1842aaa](https://github.com/ohdearquant/lionagi/tree/c1842aaabde96b8ce4c05a1ffd1cff225f23a2f7) | 0 | No tracked project settings | Eight test fixture commands and six separate TOML examples excluded |
| [Claude Code Hooks Mastery at 052ad1cb](https://github.com/disler/claude-code-hooks-mastery/blob/052ad1cbd5aeb1ec4a1def22012d1293c6225625/.claude/settings.json) | 13 | Five scripts use `__file__`. Two depend on their location with the configured flags. One of those two imports siblings. | Eleven call `load_dotenv()` without a path |
| [PostHog at 91bf421c](https://github.com/PostHog/posthog/blob/91bf421c3992a75773e7b2a5194978f76b57fa22/.claude/settings.json) | 3 | None of the three shell scripts locates files from its own script path | One runs a helper from the project working directory |

In the Python sample, withhold `notification.py` and `subagent_stop.py` in the configured
forms. Both enable notification helpers. The second also looks up modules beside the script.
In `stop.py`, `session_start.py` and `subagent_start.py`, the relevant options are off.
The eleven calls can change [where configuration is found](https://saurabh-kumar.com/python-dotenv/reference/#find_dotenv)
depending on the environment. They include both direct cases. Check that requirement at
approval. Neither external configuration names a virtual environment interpreter link.
Under this rule the two direct cases would exclude one entire layer in this sample. A
static count cannot establish portability for the others.

**Start cost.** On Apple M4, macOS 27.0.1, Python 3.15.2, load 1.27–1.30, 50 fresh processes
per case measured only copy, fsync, digest read-back and cleanup. With zero files the median
was 0.000 ms. Median, p95 and maximum were 0.785, 0.813 and 0.819 ms for 3 files (8,152 B)
and 2.996, 3.489 and 3.630 ms for 13 files (75,679 B). On macOS `os.fsync` does not force
a drive flush. Measure again if using [`F_FULLFSYNC`](https://developer.apple.com/library/archive/documentation/System/Conceptual/ManPages_iPhoneOS/man2/fsync.2.html)
for a full flush. End-to-end start cost with binding remains unmeasured. Before enabling the
rule, compare the same installed build with and without covered files on the reference machine.
Keep the global and project responses and the first of 50 fresh PreToolUse processes in
both samples. Record the file counts and bytes, median, nearest-rank p95 and maximum.
A p95 above 100 ms requires another decision before enabling the check by default.

**Acceptance.** Test every listed interpreter and flag directly, through `env` and through a
version launcher. Include `node --eval`, `node --print`, `bash -lc`, `sh -ec`, `python3 -Ic`,
`node -pe`, `python -mpkg` and `python3 -c'...'`. Verify that approval is withheld. For each
entry withheld under this list, change the project module or file it would load without
changing settings. Verify that the entry still has no approval and does not run. Verify
that a bound script cannot fall back to an original sibling.

Use a separate case for each spelling below on versions that accept it. Supply a
code input that cannot be bound. Keep the main script unchanged where there is one.
Exercise the interpreter rows directly, through `env` and through a version launcher.
Include each supported separate, attached, equals, alias and combined form, repeated
options with only the last input unbound, and nested launchers. Include a preload before
a bound script, as in `node --require ./hooks/preload.js ./hooks/check.js`. These are
minimum tests. Check every code-loading option of a listed interpreter.

| Command | Spelling | Additional input |
| --- | --- | --- |
| [Node.js](https://nodejs.org/api/cli.html) | `--require` | Preloaded module |
| Node.js | `-r` | Preloaded module |
| Node.js | `--import` | Imported module |
| Node.js | `--loader` | Loader module |
| Node.js | `--experimental-loader` | Loader module |
| Node.js | `--snapshot-blob` | Restored code |
| Node.js | `--run` | A script selected from package metadata |
| Node.js | `--test` | Discovered test files |
| Node.js | `--test-global-setup` | Test setup module |
| Node.js | `--test-reporter` | [Custom reporter module](https://nodejs.org/api/test.html#custom-reporters) |
| Node.js | `--env-file` | File setting `NODE_OPTIONS` |
| Node.js | `--env-file-if-exists` | Present file setting `NODE_OPTIONS` |
| Node.js | `--config-file` | Configuration selecting a preload |
| Node.js | `--experimental-config-file` | Configuration selecting a preload |
| Node.js | `--experimental-default-config-file` | Default configuration selecting a preload |
| [Python](https://docs.python.org/3/using/cmdline.html) and Python 3 | `-X presite=module` | Startup module on builds supporting it |
| Python and Python 3 | `-Xpresite=module` | Same startup module |
| [Bash](https://manpages.debian.org/unstable/bash/bash.1.en.html) | `--rcfile` | Interactive startup file |
| Bash | `--init-file` | Interactive startup file |
| Bash | `--debugger` | Debugger startup profile |
| Bash | `--login` | Login profile |
| Bash and zsh | `-l` | Login profile |
| `sh`, Bash and zsh | `-s` | Commands from standard input |
| `sh`, Bash and [zsh](https://zsh.sourceforge.io/Doc/Release/Files.html) | `-i` | Interactive startup file selected through the launcher |
| [env](https://man7.org/linux/man-pages/man1/env.1.html) | `-S` | Split arguments selecting a preload |
| env | `--split-string` | Split arguments selecting a preload |
| env | `-a` | Argument zero selecting a different startup profile |
| env | `--argv0` | Argument zero selecting a different startup profile |
| env | `-C` | Changed working directory selecting a different startup file |
| env | `--chdir` | Changed working directory selecting a different startup file |
| [uv run](https://docs.astral.sh/uv/reference/cli/#uv-run) | `--env-file` | File supplying interpreter startup options |

For each refusal verify that neither a prior approval nor a change to the additional
input permits execution. Include command assignments to `NODE_OPTIONS`,
`PYTHON_PRESITE`, `PYTHONPATH`, `PYTHONUSERBASE`, `PYTHONHOME`, `BASH_ENV`, `ENV`
and `ZDOTDIR` where effective. Check an unresolved launcher and a launcher that
changes the effective interpreter. As controls, approve an otherwise eligible bound
script with a passive option and one with a flag-like argument after the script name.
Verify that the argument reaches the script unchanged and no project startup code runs.

Repeat each of the eight assignment cases with the variable inherited, on builds
and in modes that read it. Use a project preload, startup module, shell startup file
or startup directory as appropriate. Test a relative resolution and a link.
In both sets, cover `PYTHONPATH` selecting `sitecustomize`, `PYTHONUSERBASE` selecting
`usercustomize` through the enabled user site and `PYTHONHOME` selecting a project
library prefix. For each Python path variable include a relative path and a link
into the project. Check an otherwise eligible `-E` invocation as a control for
variables the interpreter ignores. With
the main script and settings fixed, verify refusal for an unbound input at approval
and exclusion before the first entry when the variable first selects it at dispatch.
Check a launcher that removes the variable and a purely external inherited input
as controls. Neither alone should trigger a project-input refusal.

Keep settings bytes fixed while changing a program or a script passed to an interpreter.
Replace each original after verification and before use, including in-place and link changes.
Check the actual process executable separately from argument zero. Only approved bytes may run.
Make the last copy fail and prove that no project entry starts. Verify cleanup on all exits.
Retarget a project link to a different external path with identical bytes.
Verify that no project entry runs until new approval. Cover a second working directory,
two resolutions of the same name, additions, removals, links across the project root,
a non-regular replacement, path-dependent commands, a change during the prompt, a settings
edit, an old record, an empty checked list and mixed imported and hand-written commands.
Verify one omission notice, no project execution or refusal on omission, global delivery,
successful reapproval and no argument or envelope leakage. Check the exact diagnostic,
including a file name with a newline.

### Proposed clarification to P6 — additional context

**Status: Proposed.** The join rule describes the single reply produced by `li`.
Keep the P6 order, byte cap, plain text event set and truncation notice. Preserve
`additionalContext` in the reply, including on events where the harness may ignore
it. No entry may depend on context reaching the model as evidence of a refusal.

The [Claude Code reference](https://code.claude.com/docs/en/hooks)
describes context feedback on `Stop` and `SubagentStop` that can continue a conversation.
It describes no context delivery for `Notification` and discards `SessionEnd` output.
The [Codex reference](https://learn.chatgpt.com/docs/hooks) describes a continuation
decision on `Stop` and advisory processing for `SessionEnd`. It offers no equivalent
`Notification` delivery contract. These are reference boundaries. A dispatcher fixture
for an event demonstrates only what `li` emits. Report actual delivery separately for
each harness build and event.

## Context

LionAGI has three in-process hook mechanisms with distinct scopes, ratified by
ADR-0047: the session-scoped `HookBus` (`lionagi/hooks/`, observe/audit plane with one
hard-wired blocking point at `TOOL_PRE`), the tool-scoped preprocessor/postprocessor
chain (`lionhub/src/lionhub/agent/spec.py::HooksMixin`, full-payload mutation), and the
service-scoped `HookRegistry` on `iModel` events. All three register in-process Python
callables. The only way to run an *external program* as a hook today is
`lionhub/src/lionhub/agent/settings.py`'s `_make_shell_hook`: argv-only subprocess, stdin JSON,
fixed 10-second timeout, and — critically — no stdout read-back. An external hook can
veto (nonzero exit becomes `PermissionError` on the pre phase) but cannot rewrite
arguments, attach context, or return a structured decision.

Meanwhile the two dominant agent harnesses ship external-hook contracts of the same
*family*: a JSON envelope on stdin carrying `session_id`, `cwd`, `hook_event_name`,
and per-event fields (`tool_name`, `tool_input`, `tool_response`); an exit-code
protocol (0 = success and stdout is parsed as JSON, 2 = block with stderr as the
reason, other = non-blocking failure); a stdout decision shape
(`hookSpecificOutput.permissionDecision` with `permissionDecisionReason` and optional
`updatedInput` for `PreToolUse`; top-level `decision: "block"` + `reason` for most
other events); and a nested config shape (`hooks.<EventName>` → `[{matcher, hooks:
[{type, command, timeout}]}]`) with largely shared event names. The family
resemblance is real, but they are **not one contract**, and this ADR must not
pretend otherwise. Divergences that matter here: Claude Code configures `command`
as a shell string (with a separate args-array form for no-shell execution) while
Codex executes the configured command as shell text; Codex's `UserPromptSubmit`
input schema *requires* fields (`model`, `permission_mode`, `transcript_path`,
`turn_id`) that Claude Code does not; Codex's `PreToolUse` decision vocabulary
admits only `allow|deny|ask`; and Claude Code cancels a timed-out
`UserPromptSubmit` hook and lets the prompt proceed, i.e. fails open. Codex
additionally ships a hash-pinned trust gate: a non-managed hook's exact command
must be explicitly trusted before it runs.

The shared family is still an opportunity with a deadline attached. Users who
already maintain a hardened hook suite for Claude Code or Codex (guards,
formatters, audit loggers, notification bridges) should be able to bring most of it
to LionAGI, and hooks written against the common subset should travel the other
way. If LionAGI invents an unrelated third dialect, every hook gets written twice
and the ecosystem's existing hook tooling is unusable here. But because the two
harnesses genuinely differ, the deliverable is a **stated, versioned compatibility
profile** — exactly which events, fields, decisions, and config forms LionAGI
guarantees, and where it knowingly diverges from each harness — not a claim of
equivalence the upstream systems themselves do not have.

Named problems:

- **P1 — no structured decision channel.** `_make_shell_hook` inspects only
  `returncode`/stderr. An external guard cannot say "allow but rewrite the argument,"
  "deny with this machine-readable reason," or "attach this context to the turn."
  Every richer behavior currently requires an in-process Python hook, which
  cross-harness users cannot share.
- **P2 — no cross-harness config portability.** LionAGI's `hooks:` settings shape
  (`{pre,post,on_error}: {tool_name: [spec]}`) is structurally unrelated to the
  CC/Codex shape (`hooks.<EventName>` → matcher groups). A team running both harnesses
  maintains two disjoint configurations for the same guard commands.
- **P3 — event-vocabulary gap.** CC/Codex hooks fire on `UserPromptSubmit`; LionAGI
  has no hook point that models "an instruction is about to be submitted to the
  model." A prompt-hygiene or context-injection hook has no seam to attach to.
- **P4 — seam mismatch on tool events.** The blocking point LionAGI exposes on
  `HookBus` (`TOOL_PRE`) carries a 200-character argument summary; honoring
  `updatedInput` requires the full-payload tool preprocessor chain. Those tool hooks
  in turn do not fire for MCP-discovered tools at all today — the chain is wired per
  registered `Tool` at agent-factory time, and MCP server tools registered through
  `ActionManager.register_mcp_server` bypass it. An external `PreToolUse` hook that
  silently skips MCP tools is a security hole, not a feature.
- **P5 — no trust boundary for command hooks.** `settings.py` gates Python
  import-path hooks behind `trusted_hook_modules`, but shell-command hooks from any
  merged settings file run unconditionally. Once configs can be *imported* from
  `.claude/settings.json` or plugin bundles (ADR-0088), "whatever the file says,
  execute it" is not a defensible posture.

| Concern | Decision |
|---------|----------|
| External wire contract | D1: a versioned LionAGI compatibility profile over the CC/Codex family — exact field guarantees and named divergences, no equivalence claim |
| Event vocabulary and mapping | D2: fixed mapping table; `USER_PROMPT_SUBMIT` added with a turn-origin token consumed exactly once; unmapped events fail loud at load |
| Which internal seam serves tool events | D3: tool pre/post events route to the tool-hook chain, relocated to the `ActionManager` invoke chokepoint (Branch-mediated coverage incl. MCP; direct `FunctionCalling` construction is a documented, tested bypass) |
| Executor | D4: one exec adapter extending `_make_shell_hook` — non-empty argv only, stdout parse-back, per-hook timeout |
| Decision semantics | D5: `allow` continues, `deny` raises, `ask` fails closed, unrecognized decisions fail closed; `updatedInput` honored only at the preprocessor seam |
| Config surface | D6: CC-shaped `hooks_external:` block in `.lionagi/settings.yaml`, plus explicit import of CC/Codex hook configs with per-entry source provenance |
| Trust | D7: hash-pinned trust for command hooks that are not project-authored; provenance markers survive import |

Out of scope for this ADR:

- **HTTP / MCP-tool / prompt / agent hook handler types** (CC's `type: http|mcp_tool|
  prompt|agent`) — deferred; the D6 config schema reserves the `type` field so they
  can be added without a shape break, but v1 executes only `type: command`.
- **`Stop` / `PreCompact` / `PostCompact` events** — LionAGI's runtime has no
  turn-stop arbitration loop or context-compaction phase to attach them to. Mapping
  them before the runtime concept exists would violate the rule that a hook point
  ships with its emit site (see D2). They become mappable when the corresponding
  runtime surfaces exist.
- **Making `HookBus` blocking behavior per-config.** Blocking stays a closed,
  code-reviewed property of specific hook points, per ADR-0047's rationale that
  ordinary hooks are intentionally failure-isolated. This ADR adds one new blocking
  point (D2) through code review, not a configuration switch.
- **The plugin bundle format that can carry hook configs** — ADR-0088.

## Decision

### D1 — A versioned compatibility profile, not an equivalence claim

LionAGI defines **external-hook compatibility profile v1**: an explicit, versioned
statement of the envelope LionAGI emits, the decisions it accepts, and how foreign
configurations translate. The profile follows the CC/Codex family shape wherever the
two harnesses agree, and **names every divergence** where they do not (or where
LionAGI deliberately departs). Nothing in this ADR claims the contract is verbatim,
converged, or that arbitrary foreign hooks run unmodified — those are properties the
conformance matrix (below) must demonstrate per event, not properties asserted by
adoption.

**Stdin envelope** (one JSON object, UTF-8, single line or pretty — the hook must
parse, not line-split):

```json
{
  "session_id": "s-…",
  "cwd": "/abs/path",
  "hook_event_name": "PreToolUse",
  "harness": "lionagi",
  "tool_name": "bash",
  "tool_input": {"command": ["git", "status"]},
  "tool_response": null
}
```

**Per-event field guarantees.** Common fields (`session_id`, `cwd`,
`hook_event_name`, `harness`) are always present. Per-event fields use the CC/Codex
field names, with an explicit presence guarantee each:

| Event | Field | Guarantee |
|---|---|---|
| `PreToolUse` | `tool_name` | always; the LionAGI registered name (`Tool.function`) — see the tool-naming divergence below |
| `PreToolUse` | `tool_input` | always; the LionAGI argument dict verbatim (already an arbitrary JSON-serializable mapping, no reshaping); a returned `updatedInput` replaces this dict whole — no per-key merge |
| `PostToolUse` | `tool_name`, `tool_input` | as above |
| `PostToolUse` | `tool_response` | always; the tool result as JSON where serializable, else its string form |
| `UserPromptSubmit` | `prompt` | always; the rendered instruction text actually being submitted |
| `UserPromptSubmit` | `model` | always; the branch's active model identifier |
| `UserPromptSubmit` | `permission_mode` | always; the attached `PermissionPolicy` mode, else `"default"` |
| all | `harness` | always `"lionagi"` — a hook that must behave differently per harness keys off this; CC and Codex omit it, so its absence means "not lionagi" |

**Named divergence Dv1-1 (envelope):** Codex's `UserPromptSubmit` input schema
additionally requires `transcript_path` and `turn_id`. LionAGI has no transcript
file or turn identifier on every surface and does not fabricate values: the fields
are present when the surface has them (a persisted run's branch-snapshot path; a
flow node id) and **omitted** otherwise. A Codex hook that hard-requires them does
not run unmodified on LionAGI; it must tolerate their absence when
`harness == "lionagi"`. The import command (D6) warns when it cannot prove an
imported hook tolerates this.

**Named divergence Dv1-2 (tool naming):** matchers and `tool_name` carry LionAGI
registered tool names, not CC/Codex built-in names (`Bash`, `Read`, …). No automatic
name mapping exists in v1 — a matcher written as `"Bash"` matches a LionAGI tool
only if a tool is registered under that exact name. `li hooks import` (D6) reports
every matcher that references a name with no registered LionAGI tool so the user
can re-target it; an alias table is future work that belongs to the tool registry,
not to this profile.

**Named divergence Dv1-3 (command form):** LionAGI executes argv vectors only —
never a shell (D4). CC configures `command` as a shell string (argv is a separate
form); Codex executes command text via a shell. Import translation (D6) tokenizes a
foreign command string only when it contains no shell metacharacters; anything else
is rejected-with-reason, never reinterpreted.

**Named divergence Dv1-4 (blocking timeout):** Claude Code cancels a timed-out
`UserPromptSubmit` hook and lets the prompt proceed — fail open. LionAGI fails
closed on every blocking point (D1 timeout rule below, D5). This is a deliberate
policy divergence: an unattended runtime must not admit an action its guard never
cleared. Hook authors porting from CC must know their timeout now blocks instead of
waving through.

**Exit-code protocol**, exactly as the harnesses define it:

- exit 0 — success; stdout is parsed as JSON if non-empty (parse failure of non-empty
  stdout is logged and treated as "no structured output," not as a block).
- exit 2 — block; stderr (trimmed) is the human-readable reason; stdout is ignored.
- any other exit — hook failure; logged with stderr; execution continues (a broken
  observer must not take down the run — same failure-isolation stance as
  `HookBus.emit`).
- timeout — the process group is terminated (`aterminate_process_group`, the existing
  teardown) and treated as the "other exit" case on advisory events, and as `deny`
  (fail closed) on blocking events. A guard that hangs must not admit the action it
  was guarding.

**Stdout decision shape** on exit 0: `hookSpecificOutput.permissionDecision` +
`permissionDecisionReason` + `updatedInput` for `PreToolUse`-mapped events;
`decision: "block"` + `reason` for other events. The accepted
`permissionDecision` vocabulary is the genuine cross-harness intersection —
`allow | deny | ask` (Codex's schemas admit nothing else) — with the exact
semantics in D5. Unknown *fields* are ignored (forward compatibility with harness
spec evolution); an unrecognized *decision value* fails closed as `deny` with a
diagnostic naming the value — a guard channel does not guess at verbs it does not
know.

**Conformance matrix (acceptance artifact).** The implementation ships a
conformance test matrix: for each profile event, fixture hooks authored against the
current CC documentation and the current Codex schemas run under LionAGI, asserting
each field-guarantee row and each named divergence above. Until that matrix exists
and passes, neither documentation nor `li hooks import` output may describe a
foreign hook as running "unmodified" — the import report says "imported; verify
against profile v1" and lists the divergences that apply to that entry.

Why this way: the alternative — a LionAGI-native contract with an adapter shim per
harness — was rejected because the CC/Codex family shape is expressive enough for
every P1–P5 need, and a third unrelated dialect creates permanent translation
liability for zero expressive gain. But the opposite temptation — declaring the
family a single converged contract and adopting it "verbatim" — fails on the facts:
the harnesses differ in command form, required input fields, decision vocabulary,
and timeout semantics, so an equivalence claim would leave every implementer to
rediscover the exceptions. A versioned profile with named divergences keeps the
portability of the shared shape and makes the residual differences a checkable
contract. The profile is LionAGI-owned and versioned here; when CC or Codex moves,
the profile revs with a new version entry in Notes, never silently.

### D2 — Event vocabulary: fixed mapping, fail-loud on the unmappable

The external event names LionAGI accepts in hook configuration, and the internal seam
each drives:

| External event | Internal seam | Capability |
|---|---|---|
| `SessionStart` | `HookPoint.SESSION_START` (HookBus) | observe; `additionalContext` ignored in v1 |
| `SessionEnd` | `HookPoint.SESSION_END` (HookBus) | observe |
| `UserPromptSubmit` | `HookPoint.USER_PROMPT_SUBMIT` (HookBus, **new, blocking**) | observe or block (exit 2 / `decision: "block"`) |
| `PreToolUse` | tool preprocessor chain at the invoke chokepoint (D3) | block, rewrite via `updatedInput` |
| `PostToolUse` | tool postprocessor chain at the invoke chokepoint (D3) | observe, annotate |
| `PostToolUseFailure` | `HookPoint.TOOL_ERROR` (HookBus) | observe (exception stringified into `tool_response.error`) |

Exact semantics:

- `USER_PROMPT_SUBMIT` is a new `HookPoint` enum member **shipped in the same change
  as its emit mechanism**. Placement alone cannot express "user-originated": the
  public ingress APIs are plural (`Branch.chat()` and `Branch.chat_and_record()`
  call the low-level chat operation directly, never entering `communicate`), and
  the internal callers of the same middles are also plural (ReAct drives repeated
  synthetic `operate()` calls through the very `communicate`/`run_and_collect`
  middles a middle-level emit would live in). Any fixed emit site is therefore
  either incomplete or over-broad. The mechanism is a **turn-origin token**:
  - **Created** at each public user-ingress API — `Branch.chat()`,
    `Branch.chat_and_record()`, `Branch.communicate()`, `Branch.operate()`,
    `Branch.run()`, and `Branch.ReAct()` — and carried on the operation context as
    an explicit field threaded through the call chain (not ambient task-local
    state, which would leak across concurrently running branch operations).
    Origination is **conditional on an explicit origin disposition** threaded on
    the same call chain, with three states: *unset* (the default a genuine
    outside caller produces), *forwarded token*, and *no-origin*. A public
    ingress mints a fresh token only when the disposition is *unset*; a
    forwarded token is carried through unchanged and never re-originated; and
    *no-origin* means the call traverses the public method without ever holding
    a token. This disposition — not the method being public — is the
    deterministic rule that distinguishes a user's call to `Branch.chat()` from
    the runtime's own call to the same public method.
  - **Nested public ingresses forward, never re-originate.** The in-tree nested
    path is named: `Branch.chat_and_record()` delegates to `Branch.chat()` — it
    mints (on *unset*) before delegating and passes that same token down as the
    *forwarded* disposition, so the delegated `chat()` mints nothing and the one
    token is consumed at the chat boundary as usual. Any future public wrapper
    that delegates to another public ingress inherits this forwarding rule.
  - **Consumed exactly once** at the model-submission boundary: immediately before
    provider invocation in the chat operation (which serves the chat,
    chat_and_record, communicate, and operate→communicate paths), and immediately
    before streaming begins in the `run` middle. Consumption is
    check-and-clear: if the token is present, `blocking_emit` fires with payload
    `{session_id, branch_id, prompt}` — `prompt` being the rendered instruction
    text actually submitted at that boundary — and the token is cleared for the
    remainder of the turn; if absent, the boundary stays silent.
  - **Internal turns pass the explicit *no-origin* disposition.** Instructions
    the runtime synthesizes are issued with *no-origin* at their named seams:
    parse-repair turns, where `parse._inner_parse()` calls the public
    `Branch.chat()` — the traversal of a public method with *no-origin* mints
    nothing — and ReAct extension/final-answer turns, which drive `operate()`
    directly with *no-origin*. Their submissions find no token and emit nothing.
    For a multi-step `ReAct()` call this means exactly one emission — at the
    first model submission of the user's turn — and silence for every internal
    continuation.
  - Adding the enum member without the token mechanism and both consuming
    boundaries is forbidden; ADR-0047 already documents four never-wired hook
    points as exactly this trap, and this ADR does not add a fifth.
- **Acceptance: exact-once, enumerated per path.** The implementation ships
  integration tests asserting the emission count for every ingress: direct
  `chat()` → 1; `chat_and_record()` delegating to `chat()` → 1 total (proving
  the forwarded disposition does not re-originate); `communicate()` → 1;
  `operate()` delegating to communicate → 1; direct `run()` → 1; a `ReAct()`
  call with multiple internal extension turns and a final-answer turn → exactly 1
  total; and a failing-then-repaired parse inside any of the above → exactly 1
  total, with the repair submission itself asserted as zero additional events —
  the row names its call path, `parse._inner_parse()` → `Branch.chat()` with
  *no-origin*. A new public
  ingress added later must add its row to this matrix — the test file carries a
  comment stating that rule.
- A blocked `USER_PROMPT_SUBMIT` surfaces as the same `PermissionError`-family
  failure the blocking convention already defines, at the operation boundary: an
  interactive session fails the turn with the hook's reason; a headless DAG node
  fails that node through the node's normal error path — never a silent skip,
  never a process abort.
- `USER_PROMPT_SUBMIT` becomes the second blocking point in `HookBus` (after
  `TOOL_PRE`). The blocking set remains hardcoded in `bus.py` — extending it is a
  code change with review, not configuration (see out-of-scope).
- A config that names any other external event (`Stop`, `PreCompact`,
  `SubagentStart`, `Notification`, …) **fails at config load** with a diagnostic
  naming the event and stating that LionAGI has no seam for it — never a silent
  drop. Rationale: a user who installs a stop-guard and gets no error believes they
  are protected; silent no-op on a guard is the worst failure mode available.
- Matchers follow the harness semantics: omitted/`""`/`"*"` matches all;
  alphanumeric/`_`/`-`/space/`,`/`|` strings are exact-or-list matches; anything else
  is an unanchored regex. The matched field is `tool_name` for tool events and the
  event's primary subject otherwise. Matching is evaluated by the adapter layer
  before spawning the process — a non-matching hook costs zero subprocesses.
- LionAGI-native hook points with no external counterpart (`BRANCH_CREATE`,
  `MESSAGE_ADD`, the service-scope `HookRegistry` events) are **not** exposed to
  external hook configs in v1. Exposing them would invent event names no other
  harness recognizes, recreating the portability problem this ADR exists to remove.
  They remain reachable by in-process hooks exactly as today.

### D3 — Tool events route through the invoke chokepoint

`PreToolUse`/`PostToolUse` adapters register into the tool preprocessor/postprocessor
chain, not `HookBus` — and that chain moves to `ActionManager.invoke`, the point
every **Branch-mediated** tool call passes through.

**Coverage, stated precisely.** The guarantee of this decision is scoped to tool
calls that flow through `ActionManager.invoke()`: the Branch action path
(`act`/`operate`/`ReAct` action requests) and every tool registered on the manager,
including MCP-discovered tools. That is the entire product surface LionAGI ships
today. It is **not** a universal interception point: `FunctionCalling` is itself an
executable event that runs `Tool.preprocessor`, the callable, and
`Tool.postprocessor` directly — code that constructs a `FunctionCalling` and
invokes it bypasses the manager layer, and always has. v1 does not internalize that
constructor (privatizing a long-public API is a breaking change with its own blast
radius, recorded below as deferred hardening); instead the bypass is a **named,
documented, tested limit**: an acceptance test constructs a `FunctionCalling`
directly and asserts external hooks do *not* fire, so the boundary is a pinned
contract rather than an accident, and code review owns keeping product paths on the
manager. Deferred hardening decision, recorded for a future ADR: make
`ActionManager` the sole constructor/invoker of `FunctionCalling` (or gate direct
construction behind an internal token), at which point the guarantee upgrades from
"Branch-mediated" to universal.

The contract:

- `ActionManager` gains an optional pre/post processor pair applied inside `invoke`,
  around the `Tool` call, for **every** tool invoked through it — plain function
  tools, `Tool` objects, and MCP-discovered tools alike. The existing per-`Tool` `preprocessor`/
  `postprocessor` attributes remain and run innermost (closest to the tool), so
  current `AgentSpec`/`HooksMixin` wiring keeps its behavior and ordering
  (`security -> user -> security recheck` is preserved within the existing layer).
- The external-hook adapter attaches at the `ActionManager` layer, outermost. Order
  on a call: external `PreToolUse` hooks (config order) → spec-level pre chain →
  tool → spec-level post chain → external `PostToolUse` hooks.
- The preprocessor receives and may replace the full argument dict (`updatedInput`);
  the postprocessor receives the full result. The postprocessor applies regardless of
  result type — the current dict-only restriction on the spec-level post chain is a
  known gap and is not inherited by the new layer.
- **Rewritten arguments are revalidated before the tool runs.** The current
  `FunctionCalling` path does not re-run request-model validation after a
  preprocessor replaces arguments (a gap ADR-0047 records). This ADR does not ship
  arg-rewrite on top of that gap: after the external hooks and the spec-level chain
  have both run, the final argument dict is validated against the tool's
  `request_options` (when the tool declares one) before the callable executes; a
  validation failure is a `deny`-equivalent block carrying the validation error.
  A tool without `request_options` runs on the rewritten dict as-is — that tool
  never had schema enforcement, and the external layer does not weaken or invent
  one.
- **`security_pre` stays the last pre-stage validator.** External hooks are
  strictly outside the spec-level chain, so any `updatedInput` rewrite happens
  before `security_pre` sees the arguments; the guard therefore always validates
  the post-rewrite values that will actually reach the tool. This holds in the
  no-user-hook case too (external rewrite, no spec-level user pre-hook: the single
  `security_pre` run still sees final args, because external ran first). The
  ordering is a load-bearing invariant of this design, not an accident — an
  implementation must not move external hooks inside or after the security stage.
- `HookBus.TOOL_PRE`/`TOOL_POST`/`TOOL_ERROR` continue to fire exactly as today
  (summary payloads, audit plane). D3 adds a mutation-capable layer; it does not
  repurpose the audit layer. A config-driven external hook therefore produces both
  its own effect and the ordinary `HookSignal` audit trail. One consequence to
  know: the bus's `TOOL_PRE` emit happens in the act layer before
  `ActionManager.invoke`, so its argument summary reflects the **pre-rewrite**
  arguments by construction. The faithful post-rewrite record lives in the tool
  event itself; if the audit plane ever needs the final args, that is a follow-up
  emit-site move, decided there, not silently here.

Why this way: the alternative — wiring external tool hooks into `HookBus.TOOL_PRE` —
was rejected because that point's payload is a truncated summary by design (the audit
plane must not hold full arguments), so `updatedInput` is unimplementable there, and
because MCP tools would remain uncovered. Moving enforcement to `ActionManager.invoke`
resolves the MCP gap for the external layer without touching the ADR-0047 ownership
boundaries: the bus stays the observe/audit plane, the tool chain stays the mutation
plane, and the chokepoint is simply where the mutation plane is anchored so coverage
is total.

### D4 — One exec adapter, extending the existing executor

A single adapter turns a hook config entry into an async callable conforming to the
target seam:

```python
def external_hook_adapter(
    *,
    event: str,                    # external event name, e.g. "PreToolUse"
    command: list[str],            # argv vector — never a shell string
    timeout: float = 60.0,
    matcher: str | None = None,
) -> HookHandler | ToolProcessor:  # shape depends on the mapped seam (D2/D3)
```

- The executor extends `_make_shell_hook`'s existing subprocess model —
  `asyncio.create_subprocess_exec`, stdin JSON write, bounded wait,
  `aterminate_process_group` on timeout — and adds what P1 requires: capture and
  parse stdout on exit 0, honor the D1/D5 decision semantics, distinguish exit 2 from
  other nonzero exits (the current executor collapses all nonzero to
  `PermissionError` on pre hooks; the new one reserves that meaning for exit 2 and
  the `deny` decision).
- **Argv-only, no shell — ever, and never empty.** A string-form `command` is a
  config error with a diagnostic, not something to `shlex.split` heuristically.
  This is ADR-0095 D3's posture applied to hooks: the config shape is the argv
  vector, so there is nothing for a shell to interpret and no injection surface.
  (CC supports a shell-string form and Codex executes shell text; LionAGI
  deliberately does not import that behavior — divergence Dv1-3. Import
  translation is D6's job.) `command` must additionally be a **non-empty list of
  non-empty, non-whitespace strings** — the same invalid-argv classification
  ADR-0095 applies to callback argv from every source. The rule is enforced at
  three gates: config load, `li hooks import`, and trust recording (D7). A
  violating entry **fails config load** with a diagnostic naming the file, event,
  and entry (`hooks_external: command must be a non-empty argv list`) — load
  failure rather than ADR-0095's disable-before-launch, because a hook config is
  durable declared policy, and a declared-but-undefined guard is the silent-absence
  failure mode D2 already refuses. Consequently no trust record can ever pin the
  hash of an empty argv.
- Timeout is per-hook-configurable with a 60s default (CC defaults to 600s;
  LionAGI's runtime is frequently a synchronous step inside an orchestration DAG
  where a ten-minute stall is a run-killer; 60s is generous for a guard and loud for
  a hang). The existing fixed 10s in `_make_shell_hook` remains for the legacy
  `{pre,post,on_error}` shape until that shape is migrated.
- Concurrency: hooks for one event fire sequentially in config order (a rewrite
  must see the previous rewrite's output; parallel rewriters have no defined merge).
  Across tool calls, hook concurrency mirrors the tool-call strategy: concurrent
  tool invocations run their hook chains concurrently, so a hook touching shared
  external state (a file-backed rate limiter, a counter) owns its own mutual
  exclusion — the harness serializes within a call's chain, not across calls.

### D5 — Decision semantics, enumerated

For a blocking-capable seam (`PreToolUse` via D3, `USER_PROMPT_SUBMIT` via D2):

- `permissionDecision: "allow"` (or exit 0 with no decision) — continue; if
  `updatedInput` is present at the preprocessor seam, the argument dict is replaced
  with it and the chain continues on the new value. `updatedInput` anywhere else is
  logged and ignored (there is nothing to rewrite).
- `"deny"` — raise `PermissionError(permissionDecisionReason or stderr)`; the tool
  call or prompt submission does not happen; the error travels the existing per-seam
  error path (same as today's guard-hook denial).
- exit 2 — equivalent to `"deny"` with stderr as the reason.
- `"ask"` — **fail closed**: treated as `deny` with reason
  `"hook requested interactive approval ('ask'); no interactive approval surface
  exists in this runtime — failing closed"`. LionAGI's hook execution context is
  headless (CLI runs, scheduled runs, orchestration DAG nodes); inventing a blocking
  interactive prompt inside those is a separate product decision. Fail-open
  (`ask`→`allow`) was rejected outright: a hook author who wrote `ask` expressed
  doubt, and doubt must not admit the action unattended. Deferring the interactive
  path is also forward-safe: moving `ask` from deny to a TTY prompt later is a
  strict relaxation (more permissive, and only for `ask`; headless contexts keep
  fail-closed unchanged), so no carve-out is needed now to avoid a breaking
  semantic change later.
- Any other `permissionDecision` value — **fail closed**: treated as `deny` with a
  diagnostic naming the unrecognized value. The accepted vocabulary is the
  cross-harness intersection `allow | deny | ask` (D1); Codex's schemas admit
  nothing else, and a decision channel that guesses at unknown verbs is a guard
  that can be talked past. If a harness later standardizes a new value (a `defer`,
  a `warn`), supporting it is a profile revision recorded in Notes, not a silent
  acceptance.
- `decision: "block"` on advisory events (`PostToolUse`, `UserPromptSubmit` via the
  top-level shape) — on `USER_PROMPT_SUBMIT` it blocks (that point is blocking); on
  `PostToolUse` the action already happened, so `block` cannot un-run it: the reason
  is logged and surfaced into the branch as a system-visible note, matching the
  harnesses' own "feed it back to the model" behavior as closely as the seam allows.

### D6 — Config surface and import

`.lionagi/settings.yaml` (global + project merge, existing loader) accepts a new
`hooks_external:` block in the harness shape:

```yaml
hooks_external:
  PreToolUse:
    - matcher: "bash|shell"
      hooks:
        - type: command
          command: ["uv", "run", "guards/check_cmd.py"]
          timeout: 30
  UserPromptSubmit:
    - hooks:
        - type: command
          command: ["./hooks/prompt_hygiene"]
```

- The block name is `hooks_external`, not `hooks`, because the existing `hooks:` key
  already means the `{pre,post,on_error}` tool-name shape; overloading one key with
  two schemas discriminated by structure is a parse-ambiguity trap. The legacy shape
  keeps working unchanged; both may coexist in one file.
- `type` is required and must be `command` in v1 (reserved: `http`, `mcp_tool`,
  `prompt` — see out-of-scope). Unknown `type` is a load-time error naming the value.
- **Import, not live-read, of foreign configs.** `li hooks import claude|codex
  [path]` translates a `.claude/settings.json` `hooks` block or a Codex `hooks.json`
  into `hooks_external` entries in the project `.lionagi/settings.yaml`, reporting
  per-event: imported, or rejected-with-reason (unmappable event per D2,
  untranslatable shell command per Dv1-3, empty argv per D4, unsupported handler
  type), plus the Dv1-1/Dv1-2 warnings that apply to each imported entry.
  Live-reading `.claude/settings.json` at session start was rejected: it creates an
  invisible cross-product coupling where editing Claude Code's config silently
  changes LionAGI runtime behavior, and the fail-loud rule of D2 would make LionAGI
  refuse to start on a CC config that uses CC-only events — hostile when the file
  was written for CC, informative when the user explicitly ran an import.
- **Imported entries carry provenance in the data.** Every entry `li hooks import`
  writes includes `source: imported:claude` or `source: imported:codex` as a field
  of the hook entry itself, so the trust class survives the write, file merges, and
  later commits. An entry authored in place has no `source` field and belongs to
  the tier of the file it lives in. The loader's execution rule is D7's, driven by
  this field — *where the entry sits* never upgrades *what the entry is*.
  Promotion to project-authored status is an explicit edit: deleting the `source`
  field in the project settings file, which is a reviewed, git-diffable change —
  that visible diff is the transition mechanism, and no separate promote command
  exists in v1.
- Merge semantics across global → project: entries concatenate (project entries run
  after global entries for the same event); project may not silently delete a global
  entry — removal is done where the entry is defined. This matches Codex's
  merge-not-override layering, which is the safer semantic for guards (an org-level
  guard should not vanish because a project defined its own list).

### D7 — Trust: hash-pinned approval for non-project command hooks

Command hooks are arbitrary code execution. Trust attaches to the **entry's
provenance** (the D6 `source` field plus load location), never to the file it
happens to sit in — an imported entry inside the project settings file is still an
imported entry. The tiers:

- **Project-authored** (entry with no `source` field in the repo's
  `.lionagi/settings.yaml`): trusted as code — it is versioned, reviewed, and
  diffable exactly like the code it sits next to.
- **User-authored** (entry with no `source` field in `~/.lionagi/settings.yaml`):
  trusted — the user wrote it on their own machine.
- **Imported or plugin-bundled** (entry carrying `source: imported:*` wherever it
  sits, or any hook loaded from a plugin bundle per ADR-0088): requires an explicit
  trust record before first execution. The record pins `sha256(json.dumps(argv))`
  per hook command — argv is validated non-empty first (D4), so no record ever pins
  an empty command; `li hooks trust` lists pending commands and records approval
  into `~/.lionagi/settings.yaml` (`trusted_hook_commands: [<hash>, …]`). An
  untrusted command hook does not run: blocking events fail closed (`deny` with a
  diagnostic naming the untrusted command), advisory events skip with a warning. A
  changed argv changes the hash and re-enters pending state — an update to a
  plugin's hook is a new approval, which is the point.
- **Loader rule, exact.** Before executing any external hook command the loader
  resolves: entry from a plugin bundle → tier `plugin`; else entry has `source:
  imported:*` → tier `imported`; else → the tier of the defining file (project /
  user). Tiers `project` and `user` execute; tiers `imported` and `plugin` execute
  only when the argv hash is in `trusted_hook_commands`. There is no path by which
  location, merging, or committing a file changes an entry's tier — only the
  explicit promotion edit defined in D6.
- No bypass flag in v1. Codex ships `--dangerously-bypass-hook-trust`; LionAGI's
  hook execution frequently happens in unattended scheduled runs where a bypass flag
  in a wrapper script would become permanent invisible policy. If operational
  pressure demands a bypass, it arrives as a follow-up decision with its own
  audit trail, not as a v1 convenience.
- The existing `trusted_hook_modules` gate for Python import-path hooks is unchanged
  and orthogonal (it governs in-process code loading; this governs subprocess
  execution).

## Consequences

- A hook binary written against compatibility profile v1 (the CC/Codex common
  subset plus the named divergences) runs under all three harnesses; a foreign hook
  ports with the Dv1-1…Dv1-4 checklist rather than a rewrite. Guard suites become
  write-mostly-once; the conformance matrix is what turns that from a hope into a
  tested property.
- `ActionManager.invoke` becomes the enforcement chokepoint for Branch-mediated
  tool calls with an external layer; MCP-discovered tools stop being exempt from
  tool hooks. Contributors must know that tool-hook ordering is now two-layered
  (manager-level external, spec-level internal), that the manager layer sees every
  tool invoked through it, and that direct `FunctionCalling` construction is a
  documented, tested bypass that code review keeps out of product paths.
- Two new failure modes exist and are deliberate: a hanging blocking hook denies its
  action after timeout (fail closed), and an unmappable event name refuses to load.
  Both trade convenience for the property that a configured guard is either running
  or loudly absent — never silently absent.
- The `hooks_external` name means LionAGI carries two hook-config shapes
  indefinitely. Cost accepted: the legacy shape has production users and collapsing
  the two would couple this ADR to a migration it does not need.
- Reversal cost: D1/D5/D6 are additive and could be removed by deleting the adapter
  and loader (no core surface bends around them). D3's chokepoint relocation is the
  structural commitment — reverting it would re-open the MCP coverage gap and
  reorder the chain; treat D3 as the decision to review hardest.
- `USER_PROMPT_SUBMIT` enlarges the blocking surface: a misbehaving prompt hook can
  now stall or veto every turn. Mitigated by the 60s timeout, fail-closed-on-timeout
  semantics, and the trust gate; accepted because a prompt-hygiene gate that cannot
  block is an observer, not a gate.

## Alternatives considered

- **LionAGI-native wire contract + per-harness shims** — maximum expressive freedom
  (could expose `BRANCH_CREATE` etc. natively). Lost: every existing CC/Codex hook
  needs a shim, every LionAGI hook needs two shims to travel, and the shims are
  permanent maintenance. The CC/Codex family shape's expressiveness is sufficient
  for every P1–P5 need identified, and the compatibility profile handles the
  residual divergence at far lower cost than a full dialect.
- **Route `PreToolUse` through `HookBus.TOOL_PRE`** — smallest diff, reuses the
  existing blocking point. Lost on two hard requirements: the summary-only payload
  cannot honor `updatedInput`, and MCP tools stay invisible. Keeping the audit plane
  summary-only is an ADR-0047 property worth preserving, which forces the mutation
  work onto the tool chain.
- **Extend the per-`Tool` preprocessor attributes instead of adding a manager layer**
  — preserves a single chain. Lost: MCP tools materialize as `Tool` objects at
  discovery time in a path that never passes through `AgentSpec` wiring, so per-Tool
  attributes systematically miss them; patching every discovery path is strictly more
  invasive than one chokepoint.
- **Live-read `.claude/settings.json`** — zero-step interop. Rejected for the
  coupling and fail-loud conflicts described in D6; import-with-report keeps the
  interop win and the explicitness.
- **`ask` → interactive prompt via a new approval surface** — the faithful semantic.
  Rejected for v1: it requires a UI/TTY arbitration design (headless runs, DAG
  nodes, scheduled fires) that is its own ADR-sized decision; fail-closed preserves
  safety meanwhile and is the conservative reading of `ask`.
- **Trust nothing / trust everything for command hooks** — trusting everything is
  indefensible once configs arrive via import and plugins (P5); trusting nothing
  (hash-pin even project-committed hooks) punishes the common case where the hook
  sits in the same reviewed repo as the code and adds an approval step with no
  security delta. The source-tiered rule (D7) takes each where it is defensible.

## Notes

- Naming: the existing `StopHook` exception (chain-control: "stop remaining handlers")
  is unrelated to the harnesses' `Stop` event (turn-stop arbitration). This ADR maps
  no `Stop` event, and any future ADR that does must not reuse the `StopHook` name for
  it. Amendment 3 passes `Stop` and `SubagentStop` through to the entries registered
  for them and still maps neither to a lionagi seam.
- The CC and Codex hook specs are actively evolving surfaces. Compatibility profile
  v1 is pinned as of 2026-07-12: the field-guarantee table, exit-code protocol,
  decision vocabulary `allow|deny|ask`, and named divergences Dv1-1 through Dv1-4
  in D1. When either harness moves, the profile revs — a new version entry is
  appended here naming what changed and which side LionAGI takes; the loader and
  import command reference the profile version they implement. No revision happens
  silently.

## Implementation status (amended 2026-08-16)

The 2026-07-13 status previously recorded here was wholly stale. The namesake
external-hook capability now exists and is tested.

**Implemented and tested:**

- **D1/D4/D5, wire execution.** `lionhub/src/lionhub/hooks/external.py` constructs the
  external envelope, executes a non-empty argv command without a shell, applies
  the per-hook timeout, parses stdout decisions, distinguishes exit-code
  behavior, validates rewrites, and preserves blocking versus advisory seams.
- **D2, event mapping and turn origin.** `USER_PROMPT_SUBMIT` is wired exactly
  once for a user-originated turn and is blocking, as is `PreToolUse`; internal
  turns do not mint a user origin. The mapped session/tool events have
  conformance coverage.
- **D3, manager path.** `ActionManager.invoke()` runs the external pre/post
  sequence for ordinary and MCP-discovered Tools, revalidates rewritten input,
  and re-runs security processing against that input. Direct
  `FunctionCalling` construction remains a tested bypass and is no longer an
  acceptable end-state under ADR-0121.
- **D6/D7, configuration and trust.** `agent/settings.py` parses
  `hooks_external:`. `li hooks import claude|codex` translates foreign configs,
  and `li hooks trust` records content-pinned approval. Execution binds a
  private copy to the resolved executable/trust record to avoid re-resolution
  after approval.
- **Conformance.** Fixture tests exercise external execution, decision mapping,
  imports, trust, timeout, rewrite, and both blocking/advisory behavior.
- **Amendment 3, harness dispatch.** `lionhub/src/lionhub/hooks/dispatch.py` implements
  `li hooks run`, and `li hooks trust --project` records the project layer. The tests in
  `lionhub/tests/lionhub_tests/hooks/test_dispatch.py` cover the P9 list with fixture
  envelopes and hook scripts: envelope bytes, merge order, refusals and their exit codes,
  `on_failure`, the deadline, the exit contract with and without the fail-open variable, D7
  in this direction, the project trust record, the nesting mark, the import rejection, and
  the window record, including a home that cannot be written. The answers have not been
  checked against a live Codex session.

**Residual work and corrected boundaries:**

- The legacy `_make_shell_hook` path still exists beside the external executor
  and uses a different no-stdout contract. It must become a compatibility
  adapter or be retired; it is not a second external-hook authority.
- Some external execution and legacy paths use direct low-level concurrency or
  JSON handling rather than LionAGI's internal concurrency/serialization
  primitives. ADR-0119/ADR-0120 govern that consolidation.
- Studio/frontend configuration still drifts from the runtime profile: event
  vocabulary and command representation are duplicated and partly
  Claude-specific. The versioned runtime declaration must generate or
  contract-test those projections.
- `StopHook` (stop sibling handlers) remains unrelated to a provider `Stop`
  event (turn-stop arbitration). No adapter may conflate them.
- External hooks attached to the manager path do not close direct `FunctionCalling` or other
  callable routes. Fresh plugin Tools are resolved before manager-owned external pre/post hooks and
  therefore do receive those hooks; their separate spec-level PermissionPolicy attachment gap is
  tracked by ADR-0044/ADR-0121. ADR-0121 makes ActionExecutor the authoritative boundary.
- Post-hook reason notes remain metadata unless an owning operation explicitly
  projects them into a message. Observation delivery is governed by ADR-0120;
  it is not silently upgraded into operation control.
