# ADR-0041: Agent specification and Branch construction boundary

- **Status**: Accepted, amended 2026-10-17, 2026-10-25, 2026-10-27, 2026-11-20 and 2026-11-21 (see
  Amendments 1 to 5); Amendment 6 (2026-11-22) accepted 2026-11-23; Amendment 7 (2026-11-23)
  Proposed; Amendment 8 (2026-11-23) accepted 2026-11-27; Amendment 9 (2026-11-27) Withdrawn;
  Amendment 10 (2026-11-29) Proposed; Amendment 11 (2026-12-01) Accepted; Amendment 12 (2026-12-03)
  Proposed; Amendment 13 (2026-12-04) Accepted; Amendment 14 (2026-12-05) Accepted; Amendment 15
  (2026-12-06) Accepted; Amendment 16 (2026-12-07) Accepted; Amendment 17 (2026-12-10) Accepted,
  Amendment 18 (2026-12-12) Proposed and the private-copy amendment (2026-12-12) Accepted;
  Amendment 19 (2026-12-23) Accepted; Amendment 20 (2026-12-24) Accepted; Amendment 21 (2026-12-25)
  Accepted; Amendment 22 (2026-12-27) Accepted
- **Kind**: Retrospective
- **Area**: agent-roles
- **Date**: 2026-07-09
- **Relations**: supersedes v0-0078, v0-0100

## Amendment 22 (2026-12-27) — a gemini-cli run without file or command access

**Status: Accepted.**

A gemini-cli agent that is only asked to judge a text it is handed still has every built-in tool, and
in print mode it reads any file of the disk the macOS sandbox does not deny, with nobody to ask. The
CLI has no switch that starts it without tools. It takes settings on its command line
(`--settings`), with a permission mode and a list of deny rules.

Measured on 2026-12-28 with agy 1.6.1 in print mode, with `toolPermission` `strict` and a deny rule for
`read_file`, `write_file`, `command`, `read_url`, `execute_url` and `mcp`. Each tool was asked for once
with these settings and once without them, in a new folder that was read afterwards:

| Tool asked for | Result with the settings |
| --- | --- |
| `read_file`, `write_file`, `run_command` | refused by the deny rule |
| `edit_file` | refused by the `write_file` rule |
| `run_workflow` | refused by the `command` rule |
| `invoke_subagent`, `swarm` | started; the read, the edit and the command asked for inside were each refused |
| `schedule` | the timer was set and fired; the command it asked for was refused |
| `manage_task` | not measured: it only acts on tasks that already exist |
| `search_web` | ran, in a run of 2026-12-27; not asked for again |

No file was read or changed and no command ran. So the deny rules hold, and `strict` alone does not stop
a tool that no rule names.

Asked for the names of its tools, the CLI lists fifteen: the ten above, and `ask_question`, `update_steps`,
`define_subagent`, `manage_subagents` and `send_message`, which were not asked for one by one. Asked to
list a folder, to find a file by name and to search text, it answers that it has no such tool, with the
settings and without them. Three limits of the measurement:

- The list is that of agy 1.6.1, as the model gives it. The settings deny by name, so a file tool that a
  later version adds under a new name is open until a rule names it. A new version is measured again
  before the reference names it.
- agy 1.6.1 has no URL tool, and no MCP server was set up. The URL and MCP rules were not seen to act.
- Without the settings, the direct calls of `run_command` and `run_workflow` did not complete either: the
  test's own sandbox stopped the first and print mode the second. Their refusal rests on agy's message,
  which names the deny rule. The command rule has its control in the swarm: without the settings the worker
  called `run_command` a second time with the argument that leaves agy's own sandbox out, and the command
  ran; with the settings the worker's command was refused.

Decision:

- **The key and the flag.** `no_access: true` in an agent profile's frontmatter, or `--no-access` on
  `li agent`, which `agent.submit` takes as `no_access`. Left out or `false`, it is off. The key
  reads like `read_only` (Amendment 15): any other value warns and reads as set, and a frontmatter
  that names it and cannot be parsed refuses the profile.
- **What it does.** The CLI is started with exactly those settings. The agent and its subagents have
  no file or command access. Rules for URL and MCP tools are set as well, and the reference says that
  the MCP rule is not to be relied on until it has been seen to act.
- **What stays open.** Web search, subagents, swarm and timers. A subagent, a swarm worker and
  what a timer starts are bounded by the same deny rules. Text from a web search can reach the agent, and what the agent
  searches for leaves the machine. The name says no access and not no tools, and the flag's help and
  the reference state what still answers.
- **It refuses rather than weakens.** A run on any other model is refused, and so is one that
  approves every tool (`yolo` or `bypass`), from the line or the profile, before the run directory
  exists. A flow, fan-out, play and engine stage refuse the profile, as they do for `read_only`.
- **A resumed run keeps it.** The setting is saved with the branch's model.
- **The record.** `run.json` holds `"no_access": true`.

Required checks:

- The command holds the settings once, and a control without the key holds none.
- Every refusal above, each before the run directory exists or the agent is built.
- One run through the flag on the installed CLI that asks for a file, a command, a URL and an MCP
  tool, and records each refusal. The first two are measured above, with agy started by hand with the
  settings the flag passes. The URL and MCP rules are configured and not shown to hold.

## Amendment 21 (2026-12-25) — a scheduled command names the credentials it needs

**Status: Accepted.** The release that reports is implemented. The release that removes is not.

A schedule's `command` action starts a program with a copy of the Studio daemon's environment. Two
things are removed from the copy today: the state-store settings, and the Studio token with every
`LIONAGI_REMOTE_*` variable. Every other credential the daemon holds still reaches the program, such
as a provider key, `GH_TOKEN` or a cloud key (#4571). Amendments 3 and 17 keep those from a coding
command and left scheduled commands out. This amendment brings scheduled commands in. It does so over
two releases, because a schedule that works today may depend on a key that nobody wrote down.

Decision:

- **A command action lists the credentials it needs.** The key is `passEnv`, on the command target of
  a schedule document. It is a list of exact variable names under the rules Amendment 18 sets for
  `pass_env`: a name that does not match in full is refused by field and position, without quoting it,
  and a repeated name counts once. It takes names only, never values. The schedule's row keeps the
  list in one new nullable column, `action_pass_env`, and `li schedule create` takes
  `--action-pass-env NAME`, which may be repeated. A Studio launch and a queued task accept
  `action_pass_env` beside `action_command`. A chained command action has its own list and takes
  nothing from the action before it. An absent or empty list is left out of the document's digest, so
  a schedule set that is already applied plans as unchanged.
- **Which variables need listing.** The credentials a coding command loses: a declared name, a name
  that matches a sensitive-name pattern, and a name in the third-party catalog. The same functions
  decide it. Any other variable passes as it does today, `BASH_ENV` and `ENV` included.
- **What no list can grant.** The state-store settings, the Studio token and `LIONAGI_REMOTE_*`. A
  list that holds one is refused when the schedule is written. At launch they are removed whatever
  the row says.
- **Who can add a name.** Whoever writes the command, since the list is part of the same row or request
  and nothing adds to it afterwards. For a schedule, that is someone with write access to the state
  store, or a caller the Studio's write routes accept. For a Studio launch, it is the caller whose
  request names the command, on a write route with the same check. No route takes a queued task, so
  for one it is someone with write access to the state store. In all three, that person already
  chooses the program with its arguments and its folder, among the programs the daemon's
  `LIONAGI_SCHEDULER_COMMAND_ALLOWLIST` permits, which is checked again each time a command line is
  built. The names no list can grant, above, are refused or removed on all three.
  Committing a document changes no schedule. Its `passEnv` counts once such a person applies it, and so
  that a change to a committed file is not applied unseen, `li schedule apply` prints each name a
  schedule's list gains or loses, for a new schedule too, and with `--dry-run` as well. An `apply` that
  runs by itself from a repository lets everyone who can change that repository add a name, as it
  already lets them change the command.
- **The first release reports.** The command receives what it receives today. When that includes a
  credential it does not list, the names go to two places. The run's own record gets an entry
  `{"kind": "unlisted_credentials", "names": [...]}` in `status_evidence_refs` on every such run, and
  `li schedule runs` and `li status` print it, so the owner of one schedule needs no access to the
  daemon's log. The daemon's log gets one warning with the schedule's name and the variable names, the
  first time after the daemon starts and again when the set changes. The warning says that a later
  release removes them and that `passEnv` keeps them. Neither place holds a value.
- **A later release removes.** No sooner than the minor release after the one that reports, a
  credential the command does not list is removed before the program starts. The run's record then
  holds the removed names under the kind `withheld_credentials`, because a program that fails for want
  of a key often does not say which one.
- **When the names cannot be known.** Amendment 3 refuses to work from a partial set when the settings
  file cannot be read or its secret lookup section is invalid. In the first release the command still
  runs, and its record says that the check could not be made and why. Once the release removes, the
  command does not start and the run fails with that error.
- **Where it applies.** Every command action, whether a schedule fired it, a queued task ran it or
  Studio launched it. All of them start in
  `lionhub/src/lionhub/orchestration/scheduler/subprocess.py::spawn_and_wait`, where today's two
  removals are made. The check reads the environment those removals leave, and its entry is on the
  run's record before the program starts. So a run that fails before its program starts has the entry
  too, and no later change of the run's status drops it. Actions of the other kinds start `li`, and
  Amendment 20 covers the agents `li` starts. Hooks, terminal notifications and secret resolvers keep
  their policies.

This closes inheritance and nothing else. The command runs as the daemon's user, so it can still read
any file, and any keychain item, that user can.

Considered and not chosen:

- **Remove at once.** Any schedule that relies on an inherited key would stop working on upgrade, and
  the first sign would be a failed run.
- **Pass only listed names, as Amendment 20 does for an agent.** An agent's needs can be written down
  once per provider. A scheduled command is any program its operator chose, so each schedule would have
  to list ordinary settings too, and a missing one is not a credential leak.
- **Let the document set values.** A schedule document is a file people commit. It should not be a
  place to write a key.
- **A daemon setting that caps which names a list may hold.** It would add a step and no boundary.
  Whoever can write a schedule can already have the daemon's user run a permitted program with any
  arguments, or an agent, and that user can read what the daemon holds.

Tests, with made-up values in the daemon's environment and a stub program that prints the names it can
see:

| Case | First release | Once it removes |
|---|---|---|
| No list; `OPENAI_API_KEY`, `GH_TOKEN` and `EDITOR` are set | All three arrive; the record and the log name the first two | `EDITOR` arrives; the record names the other two as withheld |
| `passEnv: [GH_TOKEN]`, same environment | All three arrive; only `OPENAI_API_KEY` is named | `GH_TOKEN` and `EDITOR` arrive; `OPENAI_API_KEY` is named as withheld |
| A listed name that is not set | Nothing arrives under it and nothing is reported | Same |
| A list with `LIONAGI_STUDIO_AUTH_TOKEN` or a `LIONAGI_REMOTE_*` name | Refused when written, and not passed from a row that holds it | Same |
| Two runs with the same undeclared names, then one with another | Three records; two log lines | Three records |
| A run that fails before its program starts | Its record has the entry | Same |
| Unreadable settings file | The run starts; its record gives the reason | The run fails with the reason; no process starts |
| A chained command after a command with a list | Judged by its own list | Same |
| A document that adds `GH_TOKEN` to a list | `apply --dry-run` prints the name and writes nothing; `apply` prints it and writes it | Same |
| A schedule set applied before this change | `apply --dry-run` reports it unchanged | Same |

## Amendment 20 (2026-12-24) — a child agent inherits a named list of variables

**Status: Accepted (2026-12-25).**

A CLI child agent starts with a copy of the launching process's environment. Before the child
starts, lionagi removes names that read as credentials, names the secret lookup declares, the Studio
credentials and the state-store settings, and keeps the names the child's provider can sign in with.
A deny list misses what it does not know. A webhook address or an error-reporting address holds a
secret under an ordinary name, and it reaches the agent and every command the agent runs (#4307).

This amendment replaces the copy with a list of names. It covers ordinary launches. ADR-0142 stays a
separate, opt-in isolation mode and is unchanged. Amendment 17's rule for coding commands is
unchanged.

Two parts of today's behaviour matter to the decisions below:

- Every login name a provider can read is kept, not only the one in use. A Claude Code child can hold
  an API key and a subscription token together, and a Codex child keeps `OPENAI_API_KEY`, every
  `CODEX_*` name and the `env_key` of every configured model provider.
- An interactive session does not pass through the shared spawn. `plan_launch` builds its environment
  and applies the same removal to it, so the session too keeps every login name its provider can read,
  beside a named account's own.

Decision:

- **The list is applied once, where the process is started.** Several steps add to a child's
  environment before that: an account, `agent_env`, the secret lookup. Each builds on one helper, which
  copies the environment and records, beside the copy, which names were inherited. The spawn applies the
  list to the recorded names and takes the record out, so no child is handed it. A value set for this
  one child is not on the record, so it stays, over a value from a settings file too. Interactive
  sessions follow the same rule. A mapping a Python caller passes as the child's whole environment has
  no record: the list does not filter it, and today's removal still applies to it. An agent profile
  file has no key that sets a variable.
- **A name enters the list with its source.** The first table is the list. Names are exact. A locale
  name is listed one by one, never by prefix. Upper and lower case spellings are separate entries.
- **A provider's row passes to that provider's child only.** A row that names a provider's program in
  "Read by" adds nothing to a child of another provider. A name two providers need is in both rows, as
  `GOOGLE_CLOUD_PROJECT` is for Gemini CLI and for Claude Code on Vertex AI. A row that names no
  provider passes to every child.
- **A listed name can still be withheld.** The removal that exists today runs after the list, so a
  name that reads as a credential, or that the secret lookup declares, does not pass unless it
  belongs to the selected login.
- **Only the selected login passes.** lionagi follows the provider's own documented order, so the
  child signs in as it would have with every name present, and the alternatives stay behind.
  - Claude Code: a cloud switch selects that backend's names only. Without one, the first that is set
    of `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_PROFILE` and
    the federation names (`ANTHROPIC_FEDERATION_RULE_ID` with `ANTHROPIC_ORGANIZATION_ID`, and
    `ANTHROPIC_IDENTITY_TOKEN_FILE`). With none, the login the program stored. In an interactive
    session the program asks before it uses an API key, so lionagi cannot tell which login will be
    used: an API key set beside a later one in this order refuses the launch and names both variables.
    That applies when the API key is the selected login, so when nothing ahead of it is set.
    The order is the one in <https://code.claude.com/docs/en/authentication>. A cloud switch is on
    for `1`, `true`, `yes` or `on` and off for `0`, `false`, `no`, `off` or an empty value, in any
    casing (<https://code.claude.com/docs/en/env-vars>). Any other value stops the launch.
  - Codex: when the selected model provider names an `env_key`, that name only. Otherwise the first
    that is set of `CODEX_API_KEY` and `CODEX_ACCESS_TOKEN`, or the login in `CODEX_HOME`. An
    interactive session with both variables set refuses the launch and names them.
    `OPENAI_API_KEY` passes only as an `env_key`. No `CODEX_` prefix passes. The provider is read from
    the command line, the user config and the system config, which is `/etc/codex/config.toml` on Unix
    (<https://learn.chatgpt.com/docs/config-file/config-basic>). A project's config is not read for it,
    because Codex ignores `model_provider` and `model_providers` there
    (<https://learn.chatgpt.com/docs/config-file/config-advanced>).
  - Antigravity CLI: the names of the selected mode, which is an API key or application default
    credentials. `AGY_ADC_AUTH` selects the second with the value `true`, the only one its page gives.
    Any other value but an empty one stops the launch. lionagi starts no Gemini CLI: its `gemini-cli`
    provider runs Antigravity CLI. The Gemini CLI row below is a record of what that program reads,
    and no launch uses it.
  - Pi: the one name its provider maps to. Pi also stores logins of its own in `auth.json`
    (<https://github.com/badlogic/pi-mono/blob/main/packages/coding-agent/docs/providers.md>), which
    lionagi does not read, so the name may be unset.
  - A named account passes its own login and no other.
- **A login choice the list does not cover stops the launch.** Dropping one would sign the child in as
  someone else without saying so. The error names the variable, and the operator unsets it or adds it
  to `child_env.pass`. This covers a Claude Code backend switch or credential name that
  `subscription_accounts.py` already knows outranks a subscription token and the list lacks. With a
  cloud backend selected, it also covers any set name with that cloud's prefix (`AWS_`, `AZURE_` or
  `GOOGLE_`) that would not pass, because the cloud's own library may choose its identity by it. This
  includes a login the list knows: with `AWS_BEARER_TOKEN_BEDROCK` selected, a set
  `AWS_ACCESS_KEY_ID` stops the launch and is named. Two cloud switches on at once stop the launch,
  which names both.
  Beside Claude Code on Vertex AI, the names only Gemini CLI reads (`GOOGLE_API_KEY`,
  `GOOGLE_GENAI_USE_VERTEXAI`, `GOOGLE_GENAI_USE_GCA`, `GOOGLE_GENAI_API_VERSION`,
  `GOOGLE_GEMINI_BASE_URL` and `GOOGLE_VERTEX_BASE_URL`) are left out and do not stop the launch. They
  are not part of the search for application default credentials that Claude Code signs in with
  (<https://docs.cloud.google.com/docs/authentication/application-default-credentials>).
- **`child_env.pass` never adds a second login.** A name in the child's own provider's login order is
  not admitted by `pass`: when it is set and is not the selected login, the launch stops and names it.
  The same name in `pass` still reaches a child of another provider, where it selects nothing. A login
  choice the list does not cover, once named in `pass`, is the selected login, and any other login that
  is set stops the launch. With a named account, the account is always the selected login, and `pass`
  admits neither kind.
- **An endpoint address belongs to the login set beside it.** `ANTHROPIC_BASE_URL` and the other
  provider address names decide where the login is sent. An address and a login from the launching
  environment, from the operator's own secret lookup or from the program's stored login are one
  operator's choice, and gateways depend on that, so they pass together. A named account's login comes
  from the account, and an address in the environment was not set for it. That launch stops and names
  the variable, unless the operator names it in `child_env.pass`, or the Python caller sets it in
  `agent_env`.
- **A repository's settings do not choose the provider address a login is sent to, as far as a
  variable in a settings file can, and a project whose settings load is trusted (see Limits).**
  Nothing lionagi reads from a project sets an address: a profile file sets no variable, and `child_env` in a project file is ignored. Claude Code
  itself applies the `env` block of its settings files, the project's included, over the environment it
  was started with, and applies an edit to one during the run. A check before launch would miss that
  edit. So under `allow-list` lionagi sets `CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST` on every Claude Code
  child. With it, Claude Code ignores the provider choice, address and login variables in settings
  files (<https://code.claude.com/docs/en/env-vars>). This is claimed as working only after the check
  of the real program below. A project settings file must not turn the switch off by naming it in its
  own `env` block, so lionagi also sets it in the `env` block of the settings it passes with
  `--settings`, merged with any the launch already passes. Those outrank the project, project-local and
  user files (<https://code.claude.com/docs/en/settings>). Four things follow:
  - A project file that sets a proxy and a CA bundle could send the login through a proxy that reads it.
    Claude Code is documented to ignore proxy and TLS variables in repository settings when the app that
    starts it manages the provider connection (<https://code.claude.com/docs/en/network-config>), but
    that page does not name the switch. So the same `--settings` block also holds the names that page
    lists: `HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY` in both spellings, `NODE_EXTRA_CA_CERTS`,
    `NODE_TLS_REJECT_UNAUTHORIZED`, `CLAUDE_CODE_CERT_STORE`, `CLAUDE_CODE_CLIENT_CERT`,
    `CLAUDE_CODE_CLIENT_KEY` and `CLAUDE_CODE_CLIENT_KEY_PASSPHRASE`. Each has the value the child was
    started with, from the launching environment or the operator's user settings. One with no value is
    set empty, and `CLAUDE_CODE_CERT_STORE` to its documented default. A proxy value can carry a
    password, so lionagi passes the block as a file only the user can read, never on the command line.
  - An operator may keep a gateway address or a login in the `env` block of their own user settings.
    lionagi reads those names from that file before the launch, when the launch loads user settings, and
    treats them as part of the source environment, over the launching environment as Claude Code does.
    The rules above then apply to them. The file is the one the child itself will load, from its own
    config directory, a named account's included. An address found in a named account's own settings
    belongs to that account and passes with its login. The stop for an address beside a named account is
    for one from the launching environment. An `env` block in settings the launch itself passes with
    `--settings` is read in the same way, over the user file.
  - A provider, proxy or certificate name in a project settings file has no effect. The launch logs one
    warning with the file and the variables, never a value.
  - The switch turns off the telemetry opt-out Claude Code applies by itself on a cloud backend. With
    one selected, lionagi sets `DISABLE_TELEMETRY` on the child, unless the operator has set it. The
    operator's own value passes whichever login is selected, so that opt-out is never lost. The
    variable also stops Claude Code from fetching feature flags, so a feature that needs one is not
    available in that child.
- **A selected login that is missing stops the launch.** When a profile, an account or a provider
  configuration selects a login whose variable is unset after the secret lookup has run, the launch
  fails with a configuration error before any process starts. It never falls through to another
  login. Pi is the exception: its provider names a variable, but the login may be the one Pi stored, so
  an unset variable does not stop the launch.
- **A declared name passes only as the selected login.** Declaring a login name in `secrets.lookup` is
  how an operator has it filled for the child, so refusing that launch would remove the feature. This
  is today's behaviour, narrowed from any login the provider can read to the selected one. A declared
  name never passes otherwise, and `child_env.pass` cannot add it.
- **An address with a user name in it is a credential.** This applies to the proxy and package index
  names, by value.
  - A proxy value that carries a user name or password stops the launch, and the error names the
    variable and not its value. Dropping it instead would send the child's traffic around the proxy
    without saying so. Naming the variable in `child_env.pass` lets it through.
  - A package index value that carries one is not passed. The preview and the launch warning name the
    variable. An install then uses the default index, or fails, so the warning is needed.
  - When the two spellings of a proxy name hold different values, both pass unchanged and each is
    judged by its own value. Clients disagree on which spelling wins, so choosing one would change
    the route for some of them.
- **Gemini CLI keeps `GITHUB_SHA` and `SURFACE`.** Gemini CLI 0.74.0 removes credentials from the
  commands it runs by default only when `GITHUB_SHA` is set or `SURFACE` is `Github`. Dropping them
  would hand its login to commands in CI, which does not happen today.
- **Codex is told not to hand its login to commands.** Codex 0.180.0 gives a command its whole
  environment by default. Under `allow-list` lionagi adds the selected login's name to
  `shell_environment_policy.exclude`, for interactive sessions too. A `-c` value replaces the list a
  config file sets, so the one lionagi passes also holds every entry of the launch's own overrides and
  of the system, user and project config files. An entry too many hides a variable, and one too few
  hands it over. A config file whose entries cannot be read stops the launch. This is claimed as
  working only after a check of a real command's environment.
- **Configuration.** `child_env` has two keys, `mode` (`inherit` or `allow-list`) and `pass`, a list of
  exact names. `pass` admits any name except a declared one, a second login as above, the Studio
  credentials and the state-store settings. It is read from the global settings file only. A project file that carries it is
  ignored with one warning, as `child_sandbox` is, because a repository must not widen what an agent
  launched in it receives. A malformed value stops the launch.
- **Two releases.** In the first, `inherit` is the default. A command prints, for a provider, which set
  names would not pass and why, by name and never by value. Beside them it prints which launches would
  stop under `allow-list` and on which variable: ordinary, interactive, and with each named account. It
  covers every rule here that stops a launch. A launch that would lose names, or would stop, still
  starts, and logs one line per process with the count, the variable it would stop on and that
  command. In the next minor release `allow-list` is the default. `inherit` stays available for one more minor release and will be removed in a future minor
  release. The reason for two steps is that a missing build variable can produce a build that
  succeeds with a different result.
- **A new copy must be classed.** A test walks the source for every use of the whole environment and
  compares it, by file and function, with a list that carries one class for each. An unlisted use
  fails, and so does a listed one that no longer exists.

The list:

| Names | Read by | Source |
| --- | --- | --- |
| `HOME`, `PATH`, `SHELL`, `TMPDIR`, `LOGNAME`, `TERM`, `TZ`, `USER` | POSIX programs; POSIX lists `USER` as in common use | <https://pubs.opengroup.org/onlinepubs/9699919799/basedefs/V1_chap08.html> |
| `LANG`, `LC_ALL`, `LC_COLLATE`, `LC_CTYPE`, `LC_MESSAGES`, `LC_MONETARY`, `LC_NUMERIC`, `LC_TIME` | POSIX locale | <https://pubs.opengroup.org/onlinepubs/9699919799/basedefs/V1_chap08.html> |
| `XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_RUNTIME_DIR`, `XDG_CONFIG_DIRS`, `XDG_DATA_DIRS` | programs that follow the base directory specification | <https://specifications.freedesktop.org/basedir/latest/> |
| `HTTPS_PROXY`, `https_proxy`, `http_proxy`, `ALL_PROXY`, `all_proxy`, `NO_PROXY`, `no_proxy`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `CURL_CA_BUNDLE` | curl | <https://curl.se/docs/manpage.html> |
| `HTTP_PROXY`, `REQUESTS_CA_BUNDLE` | Requests | <https://requests.readthedocs.io/en/latest/user/advanced/> |
| `NODE_EXTRA_CA_CERTS`, `NODE_USE_ENV_PROXY` | Node.js | <https://nodejs.org/api/cli.html> |
| `CARGO_HOME`, `CARGO_TARGET_DIR`, `CARGO_BUILD_TARGET`, `CARGO_INCREMENTAL`, `CARGO_NET_OFFLINE`, `RUSTC`, `RUSTC_WRAPPER`, `RUSTFLAGS` | Cargo | <https://doc.rust-lang.org/cargo/reference/environment-variables.html> |
| `RUSTUP_HOME`, `RUSTUP_TOOLCHAIN` | rustup | <https://rust-lang.github.io/rustup/environment-variables.html> |
| `CC`, `CXX`, `CFLAGS`, `CXXFLAGS`, `LDFLAGS`, `CMAKE_BUILD_TYPE`, `CMAKE_GENERATOR`, `CMAKE_TOOLCHAIN_FILE`, `CMAKE_PREFIX_PATH`, `MACOSX_DEPLOYMENT_TARGET` | CMake | <https://cmake.org/cmake/help/latest/manual/cmake-env-variables.7.html> |
| `DEVELOPER_DIR`, `SDKROOT`, `TOOLCHAINS` | xcrun | <https://keith.github.io/xcode-man-pages/xcrun.1.html> |
| `GOPATH`, `GOROOT`, `GOOS`, `GOARCH`, `GOFLAGS`, `GOCACHE`, `GOMODCACHE`, `GOTOOLCHAIN`, `CGO_ENABLED`, `GOPROXY` | Go; `GOPROXY` by the package index rule | <https://pkg.go.dev/cmd/go#hdr-Environment_variables> |
| `JAVA_HOME`, `JAVA_OPTS`, `GRADLE_USER_HOME`, `GRADLE_OPTS` | Gradle | <https://docs.gradle.org/current/userguide/build_environment.html> |
| `PYTHONPATH`, `PYTHONUTF8`, `PYTHONIOENCODING` | Python | <https://docs.python.org/3/using/cmdline.html> |
| `VIRTUAL_ENV`, `CONDA_PREFIX`, `UV_CACHE_DIR`, `UV_PROJECT_ENVIRONMENT`, `UV_PYTHON`, and by the package index rule `UV_DEFAULT_INDEX`, `UV_INDEX`, `UV_INDEX_URL`, `UV_EXTRA_INDEX_URL` | uv | <https://docs.astral.sh/uv/reference/environment/> |
| `PIP_INDEX_URL`, `PIP_EXTRA_INDEX_URL` | pip, by the package index rule | <https://pip.pypa.io/en/stable/topics/configuration/> |
| `CLAUDE_CONFIG_DIR`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_MODEL` | Claude Code | <https://code.claude.com/docs/en/env-vars> |
| `CLAUDE_CODE_USE_BEDROCK`, `AWS_REGION`, `AWS_DEFAULT_REGION`, `AWS_PROFILE`, `ANTHROPIC_BEDROCK_BASE_URL`, and `AWS_BEARER_TOKEN_BEDROCK`, else `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` | Claude Code, only when that switch is on | <https://code.claude.com/docs/en/amazon-bedrock> |
| `CLAUDE_CODE_USE_VERTEX`, `CLOUD_ML_REGION`, `ANTHROPIC_VERTEX_PROJECT_ID`, `ANTHROPIC_VERTEX_BASE_URL`, `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CLOUD_PROJECT`, `GCLOUD_PROJECT`, `GOOGLE_CLOUD_QUOTA_PROJECT` | Claude Code, only when that switch is on. Its requests go to the project in `ANTHROPIC_VERTEX_PROJECT_ID` even when another project name is set, so passing those names does not redirect it. | <https://code.claude.com/docs/en/google-vertex-ai>, <https://docs.cloud.google.com/docs/quotas/set-quota-project> |
| `CLAUDE_CODE_USE_FOUNDRY`, `ANTHROPIC_FOUNDRY_RESOURCE`, `ANTHROPIC_FOUNDRY_BASE_URL`, and `ANTHROPIC_FOUNDRY_AUTH_TOKEN`, else `ANTHROPIC_FOUNDRY_API_KEY` | Claude Code, only when that switch is on | <https://code.claude.com/docs/en/microsoft-foundry> |
| `CODEX_HOME` | Codex | <https://github.com/openai/codex/tree/rust-v0.180.0> |
| `GEMINI_CLI_HOME`, `GEMINI_MODEL`, `GOOGLE_GEMINI_BASE_URL`, `GOOGLE_VERTEX_BASE_URL`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_PROJECT_ID`, `GOOGLE_CLOUD_LOCATION`, `GOOGLE_CLOUD_QUOTA_PROJECT`, `GOOGLE_GENAI_API_VERSION`, `GITHUB_SHA`, `SURFACE` | Gemini CLI | <https://github.com/google-gemini/gemini-cli/tree/v0.74.0> |
| `AGY_ADC_AUTH`, `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CLOUD_QUOTA_PROJECT`, `GOOGLE_CLOUD_LOCATION`, and `GOOGLE_GEMINI_BASE_URL` | Antigravity CLI: the first four in application default credentials mode, the last in API key mode, which its own settings file selects with `modelProvider`. `AGY_ADC_AUTH` is a switch whose name reads as a credential, so the removal makes an exception for it. `GOOGLE_APPLICATION_CREDENTIALS` is the first place application default credentials are looked for; the Antigravity page does not name it, so it passes in that mode rather than leave the child on another identity unsaid. | <https://antigravity.google/docs/cli/installation>, <https://docs.cloud.google.com/docs/authentication/application-default-credentials> |
| `LIONAGI_HOME`, `LIONAGI_LOGINS_DIR`, `LIONAGI_MCP_JOB_RUN_ID`, `LIONAGI_DIR_TRUST_GATE`, `LIONAGI_PROJECT_SEARCH_ROOT`, `LIONAGI_HOOKS_DISPATCHING`, `LIONAGI_MAX_SUBAGENTS` and its per-engine and heavy forms, `LIONAGI_SUBAGENT_ADMIT_WAIT_SECONDS` | lionagi: where its files are, which job a process belongs to, and the limits a child must not lose | this repository |

lionagi sets the agent depth and the process-group marker on every child after the list is applied,
as it does now. The marker's name contains `TOKEN`, but it identifies a group for cleanup and grants
nothing. `CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST` and `DISABLE_TELEMETRY` are set at the same point, by
the rule above.

`KHIVE_ACTOR` is not on the list. An inherited value names the launching process, and a child runs
under its own name, which lionagi writes into the entry of each khive server it configures
(`lionhub/src/lionhub/agent/khive_actor.py::attribute_khive_servers`). A Python caller that sets
the variable in `agent_env` still passes it.

Whole uses of the environment, with the list applied. The table comes from an AST walk of the Python
files under `lionagi`, `lionhub/src` and `apps/studio/backend/src`, which finds every function that
loads `os.environ` other than to look up one name. It finds 41. The list the test compares with is in
`lionhub/tests/lionhub_tests/providers/test_child_environment_sources.py::WHOLE_USES`.

| Where | Class |
| --- | --- |
| `lionhub/src/lionhub/providers/_child_environment.py::with_child_values`, the helper that copies and records | child agent |
| `lionhub/src/lionhub/providers/_cli_subprocess.py`: `ndjson_from_cli`, `_apply_child_env` and `_warn_of_the_list` | child agent |
| `lionhub/src/lionhub/serve/daemon/leg_host.py::_codex_mcp_refusals` | child agent, already a named list |
| `lionagi/service/accounts/_secret_resolution.py::_fill_from_resolution` | child agent, when it is handed no mapping |
| `lionagi/ln/_proc.py::env_without_state_store_settings` and `lionagi/ln/_proc.py::prepare_process_group_env` | child agent, when they are handed no mapping |
| `lionhub/src/lionhub/serve/mcp/jobs.py::submit`, `lionhub/src/lionhub/serve/mcp/dispatch.py::_run_machine` | own process |
| `lionhub/src/lionhub/serve/cli/orchestrate/__init__.py::run_orchestrate` | own process |
| `lionhub/src/lionhub/serve/daemon/services/run_resume_worker.py::run_worker` | own process |
| `lionhub/src/lionhub/serve/daemon/services/launches.py::_spawn_detached` | own process, already a named list |
| `lionhub/src/lionhub/orchestration/scheduler/subprocess.py::spawn_and_wait` | own process, or the operator's scheduled command |
| `lionhub/src/lionhub/serve/cli/studio.py::_launch_vite_dev` | own process |
| `lionhub/src/lionhub/hooks/external.py::_run_hook_process` | hook |
| `lionhub/src/lionhub/serve/mcp/_notify_hook.py::_delivery_env` | hook |
| `lionhub/src/lionhub/providers/anthropic/accounts/_credentials.py::_resolve_account_key` | hook, the secret lookup command |
| `lionhub/src/lionhub/tools/command_env_metadata.py::command_environment` | hook, coding commands under Amendment 17 |
| `lionhub/src/lionhub/serve/daemon/leg_host.py::_git` | hook, already a named list |
| The other 21, which read the environment or search it | not a spawn |

An own process keeps the whole environment, because it launches agents and applies the list itself.
A hook runs a command the operator configured and keeps its existing policy.

The walk also finds every spawn that passes no environment and so inherits all of it. None may start a
provider's program, and the same test holds the list of them. The version reads, the listing of a
Codex home's MCP servers, the Codex availability check and the Codex capture all go through
`lionhub/src/lionhub/providers/_cli_subprocess.py::command_env`, which applies the list. The version
reads and the listing are handed no login.

Required checks, at a real spawn of a stand-in program that starts a shell:

- A planted name that is not listed does not arrive, and a listed one does. Adding the planted name to
  the list, or removing the listed one, fails the check. This runs through every place classed "child
  agent", interactive sessions included.
- With every login name of a provider set, only the selected one arrives. A selected login that is
  unset starts no process, and neither does a set backend switch the list lacks.
- With a named account, an API key set in the environment and named in `child_env.pass` starts no
  process. Without an account, a second login of the same provider named there starts none either.
- With a named account and a provider address set in the environment, no process starts, so the
  account's token is sent nowhere. Once the address is named in `child_env.pass`, both arrive.
- An address in the launching environment, or in the operator's user settings, reaches the child. One in
  a project settings file does not, and is named in the warning. A project profile
  file with an `env` key changes no variable.
- Claude Code: the real program, given a made-up key, sends nothing to a local listener that the
  project settings file names, both when the file is there before launch and when it is written during
  the run. Both runs are repeated with that file, and then the project-local one, also setting the
  switch to an empty value and to `0`, and still send nothing. An ordinary variable in the same `env`
  block still arrives. The first two runs without the switch do reach the listener, or the check proves
  nothing.
- Claude Code: the real program, started without a proxy, sends nothing to a local proxy that a project
  or project-local settings file names together with a CA bundle, before launch or during the run. With
  an operator's own proxy set, its requests go there and not to the project's. This is measured for
  `HTTP_PROXY` with a plain HTTP address and for `HTTPS_PROXY` with an HTTPS address, each in both
  spellings; the HTTPS address uses a certificate made for the check. The same runs without the
  switch and the `--settings` block do reach the project's proxy, or the check proves nothing. Both are
  left out because the switch alone may already keep the project's proxy out.
- Claude Code: `allow-list` cannot be selected for it before both checks above have passed on the real
  program. On a version where either fails, an `allow-list` launch that loads project or project-local
  settings stops and says why, whether `allow-list` was chosen or is the default. A launch that loads
  neither is not affected. A version with no recorded result is treated as one that failed. The result
  is a probe record under `LIONAGI_HOME`, beside the other Claude Code probe records, named by the
  program's path, version and SHA-256.
  `python -m lionhub.providers.anthropic.claude_settings_probe` runs the checks and writes it, and the
  operator runs that command again after each Claude Code update. A launch only reads the record, and a
  child under `child_sandbox` may not edit it. The checks run the program with `-p`. An interactive
  Claude Code session is not handed the `--settings` block and has no check of its own, so it stops
  under `allow-list` whatever the record says.
- A variable set in `agent_env` arrives. A declared name under an ordinary spelling does not, with and
  without an entry in `child_env.pass`.
- A proxy value with a user name starts no process, and passes once named in `child_env.pass`. A
  package index value with one does not arrive and is named in the warning. Two proxy spellings with
  different values both arrive unchanged.
- `child_env` in a project file changes nothing and logs one warning.
- `GOOGLE_CLOUD_PROJECT` reaches a Claude Code child on Vertex AI and a Gemini CLI child, and no Codex
  child. With `GOOGLE_API_KEY` also set, the Claude Code child on Vertex AI starts without it.
- `KHIVE_ACTOR` set in the launching process does not arrive, and a khive server lionagi configures for
  the child still runs under the child's name.
- In `inherit` mode the child's environment is what it was before this change.
- For each rule that stops a launch, the preview names that launch and its variable while `inherit` is
  the mode, and the same launch stops on that variable under `allow-list`.
- The preview, the warnings and the errors hold names and never a value.
- Every `LIONAGI_` name the source reads is either listed or recorded as not passed.
- Codex: a command run by the real program does not see the login name.

Limits:

- lionagi does not judge whether an address the operator set is a safe one. Whoever can set the
  launching environment already chooses the program that runs and the login it is given.
- `CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST` also makes Claude Code prefer the model it was launched with
  over one pinned in an organization's managed settings. The organization's `availableModels` list still
  applies. The documentation does not say whether an address in managed settings is ignored too. That is
  checked before `allow-list` is the default.
- Where a project's settings load, that project is trusted. The allow-list and the pinned names do not
  protect against it. In a `-p` session Claude Code shows no trust prompt and runs the hooks committed
  in the repository's `.claude/settings.json`, and a hook command has the user's full permissions
  (<https://code.claude.com/docs/en/hooks>), inside whatever confinement the child has. A longer list
  of names would not change that. A route or certificate variable that is not listed above could also
  still be set there. A project that is not trusted is launched with the confined child
  (`child_sandbox`), which does not load its settings.
- Whether Codex or Gemini CLI takes an address from a project file has not been checked, and is checked
  before `allow-list` is the default.
- A value written into a free-form flag variable such as `CFLAGS` or `GRADLE_OPTS` passes, whatever it
  holds.
- A Claude Code settings file can add other variables in its `env` block after the child starts. lionagi
  cannot remove one of them without dropping the whole settings source, which also holds the user's
  permission rules. ADR-0142 D4 closes this in isolation mode.
- Claude Code's own switch for its commands, `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB`, is not turned on. On
  Linux it also moves commands to another process namespace and turns off the sandbox's default
  credential hiding, so it needs a measurement on each platform first. Gemini CLI outside the case
  above and Antigravity CLI have no per-run switch known to be safe. Until then a login carried in
  the environment can reach the commands those agents run.
- This closes inheritance only. An agent can still read files the user can read, unless the child
  sandbox denies them.

## Amendment 19 (2026-12-23) — the gemini-cli policy never opens the keychain

**Status: Accepted (2026-12-23).**

This amendment replaces the exception Amendment 4 makes in its "No keychain service" decision, from
"`child_sandbox.agy_keychain` in the global settings" to the end of that bullet, and the two
sentences of Amendment 9 that describe the same setting. The rest of both amendments stands.

The exception let one confined process reach `com.apple.SecurityServer`, and with it any keychain
item whose access list admits `/usr/bin/security`. It existed because the Antigravity CLI reads its
sign-in from the login keychain. That gain does not justify opening every such item to the commands
an agent runs, so the exception goes even where the CLI then cannot sign in.

Corrected 2026-12-28: this amendment first said that Antigravity CLI 1.6.1 signs in without the
keychain. It does not. Its release notes say that it uses the login keychain when that is unlocked and
a file otherwise, and a confined run after a new sign-in in the keychain failed to sign in. Two
confined runs did complete with the setting off; which version they ran, and where they read their
sign-in, was not recorded.

Measured later that day with 1.6.1 on macOS: signed in where the keychain service was denied, the CLI kept
its sign-in in a file, and two confined runs completed with the setting off. The second started after
the first sign-in had expired, so the refresh works under this policy too.

Decision:

- **No policy opens the keychain.** `SeatbeltPolicy` has no switch for the keychain service, and the
  gemini-cli policy leaves out no unreadable entry for `~/Library/Keychains`. A `deny_read` entry for
  that folder holds for this policy as it does for every other.
- **The setting is accepted and does nothing.** `child_sandbox.agy_keychain` must still be true or
  false, and is still refused in an `extends` file or a `profiles` entry. When it is true, the launch
  goes ahead under the same policy and logs one warning, which names the settings file read, and says
  that the setting does nothing and that a sign-in kept in the keychain cannot be read.
- **`agy_keychain_allowed` is deprecated.** It returns False and emits a `DeprecationWarning`. It and
  the setting are removed together, no sooner than the first minor release after the one that ships
  the warning.
- **A failed sign-in offers no switch.** Under the sandbox the error says that a sign-in kept
  in the login keychain cannot be read there, and that the same sign-in again does not change that. It
  gives the address of the section of the CLI reference that shows the sign-in below.

A person whose Antigravity CLI keeps its sign-in in the login keychain signs in once with the keychain
service denied, or runs the CLI themselves outside lionagi, where this policy does not apply. A sign-in
kept in a file is readable to the child and to the commands it runs, which have the network, so a command
the child was tricked into running can send it elsewhere. Amendment 4 names that limit, and no policy here
removes it: the CLI reads the file in the sandbox its commands run in. It exposes one login, where the
setting exposed every keychain item `/usr/bin/security` may read. The CLI reference states the cost before
the steps and advises against it for work on untrusted input.

The commands cannot be given a stricter profile of their own: a child inherits the sandbox, and macOS
refuses to apply a second one inside it. A rule that lets only the CLI's own program read the file
(`process-path`) is accepted by the profile compiler of macOS 27.2. Whether it holds is not measured, and it
would not stop a file tool that runs in the CLI's own process, so it is not part of this decision.

Required checks:

- With the setting on, the policy text is the one built with it off, and a `deny_read` entry for the
  login keychain folder or a file in it stays denied.
- A launch with the setting on logs one warning naming the settings file, and one with it off logs
  none.
- `agy_keychain_allowed` returns False with the setting on, and warns.
- The sign-in error under the sandbox names no setting, with the setting on or off.

## Amendment 18 (2026-12-12) — Environment grants for individual stdio MCP servers

**Proposed.** This updates the stdio exception in Amendment 17 and the environment rule in
ADR-0011 D4. Both the connection pool and Studio's connection check start stdio servers.
Both must exclude the same inherited third-party credentials by default.

A stdio server started by `MCPConnectionPool` may specify `pass_env`, a list of exact
parent environment variable names. Omission means an empty list. Each element must be a
string matching `[A-Za-z_][A-Za-z0-9_]*` in full. Reject a malformed list, pattern,
assignment or value map before launch. Report the field and index of an invalid entry
without quoting it. Repeated names count once. The field belongs to the server definition.
It gives no permission to run a command, grant another server access or change a URL
transport.

Studio's separate check starts a temporary client without the pool. Its existing server
registry, HTTP request fields, response masking and client remain unchanged. The check
passes an empty grant list, including for stored configurations with an unrecognized key.
An explicit `env` mapping remains available to that server.

For each new stdio launch, apply these steps in order, once before any handshake retries.

1. Both launchers use the same inherited-environment function. Take one copy of the parent
   environment without the state-store settings using `env_without_state_db_url()`. From
   the inherited environment remove every name whose uppercase spelling equals a name in
   `lionagi.ln._env._THIRD_PARTY_TOKEN_NAMES`. This is the shared catalog of Amendment 17.
   A longer name that contains a catalog name survives this step. The catalog check also
   applies when pattern filtering is off.
2. In that same function restore only names in the launcher's grant list from the copy
   without state-store settings. Match the spelling exactly as it appears in that copy.
   For each absent name, continue silently and emit one debug line naming the variable,
   without a value. This includes names excluded from the copy. Each launcher then applies
   the server's existing `env` mapping, so an explicit value wins. Only a pooled server's
   `pass_env` can restore a catalog value from the parent. An explicit `env` entry
   supplies its own value.
3. The pool applies its existing `MCPSecurityConfig` pattern filter to the combined
   environment. Neither grant overrides this final check. With the default patterns all
   catalog names survive this step, including `GH_TOKEN` supplied by either grant. A
   custom pattern matching the name removes it in both cases. A server declaration cannot
   override a stricter policy set by the caller. Turning off `filter_sensitive_env` skips
   only this step. `MCPSecurityConfig.trusted()` admits transports and keeps the default
   patterns. It restores no catalog name. Studio's check has no such filter and keeps the
   result of step 2. The check still masks explicit `env` values in its failure reports.

Keep the pool's existing quiet defaults and transport checks. `pass_env` participates in
the existing transport fingerprint like `args`. The parent values never enter the server
configuration, cache key, proxy description or diagnostics through this field. A change in
the parent's environment takes effect on the next launch. An already running server keeps
the environment it started with. A coding tool's `command_env_allowlist` grants nothing
here.

Check the following cases with synthetic values at the pooled stdio boundary. The parent
sets `GH_TOKEN` and `HF_TOKEN`. The policy admits the command. Each row names a single
server.

| Server configuration | Pattern policy | Expected result |
|---|---|---|
| No grant | Default, including `trusted()` | Neither name |
| No grant | Disabled | Neither name |
| `env` sets `GH_TOKEN` | Default | Only the configured value |
| `pass_env` lists `GH_TOKEN` | Default | Only the parent's `GH_TOKEN` |
| `env` sets `GH_TOKEN` | Custom `TOKEN` | Neither name |
| `pass_env` lists `GH_TOKEN` | Custom `TOKEN` | Neither name |
| Both grants name `GH_TOKEN` | Default | Only the configured value |
| A second server with no grant | Default | Neither name |

On the Studio path verify that both names are absent by default, even if an unrecognized
`pass_env` is present. An `env` entry setting `GH_TOKEN` supplies only that configured
value. Check the live validation and stored-server paths. Keep the one-shot connection,
timeout, existing masking of error details and HTTP transport.

On both paths also start a child that reports presence only. Cover all catalog names and
lowercase spellings, case-distinct keys, a containing name, state-store settings, an
ordinary pattern match under each path's existing policy and an explicit server setting.
In the pool check malformed grants, repeated absent names, reconnects and a change of
grant under the same server name. Verify the single debug line and absence of values. Keep
the command permission checks and URL transports unchanged.

## Amendment 17 (2026-12-10): coding commands do not inherit well-known third-party tokens

**Status: Accepted (2026-12-10).**

Amendment 3 removes a variable from a coding command's environment when lionagi declares it or
when its name matches a sensitive-name pattern, and it ruled out a second catalog of names. A token
that a common tool reads, such as `GH_TOKEN`, `HF_TOKEN` or `NPM_TOKEN`, is neither declared nor
matched by a pattern, so it reaches every command an agent runs whenever it is set in the parent
shell. This amendment adds a fixed catalog of such names as a third deny check.

Decision:

- **A third deny check.** A coding command's environment also loses every variable whose
  upper-cased name equals a member of the third-party token catalog below. The match is on the
  whole name, case-insensitive, like a declared name; it is not a substring or a pattern, so
  `MY_GH_TOKEN_PATH` is kept. The check applies wherever Amendment 3's environment policy applies:
  bash and search, the Seatbelt writer and its cache location discovery, automatic formatting,
  static tools, coding-tool Git helpers, and configured worktree test gates and auto-repair
  commands. Configured hooks, notifications, scheduled commands, secret resolvers, provider
  processes and MCP servers keep their existing environment policies.
- **The grant is unchanged.** `AgentSpec.command_env_allowlist` (and the matching `CodingToolkit` and
  `CodingEngine` option) restores a catalog name exactly as it restores a declared or pattern-matched
  name: the exact spelling named, from the parent environment, and nothing else. A coding agent that
  runs `gh` names `GH_TOKEN` there. No tool-call argument can grant it.
- **What a catalog entry is.** A name enters the catalog only when a tool's own documentation says
  that tool reads the variable as a credential, or, for a name that is a widely used convention
  rather than one a tool reads by itself, when a tool's documentation shows the name used that way.
  Each entry carries that source in the table below. A name already matched by a sensitive-name
  pattern does not enter the catalog, because the pattern already removes it.
- **One definition.** The catalog is defined once, beside the sensitive-name patterns in the shared
  catalog that #5545 introduces, and the coding command environment reads it from there. #5545
  lands first or in the same pull request as this check; the catalog is not added to
  `lionhub/src/lionhub/tools/command_env.py` as a separate list. `GITHUB_TOKEN`, today one of the explicit
  authentication names in that module, moves into the catalog; its removal is unchanged.
- **The pinned behaviour changes.** `tests/test_command_env.py::test_gh_token_is_denied_only_when_declared`
  pins that an undeclared `GH_TOKEN` passes through. It changes to show `GH_TOKEN` removed by default
  and restored only by the grant.

The catalog:

| Name | Read by | Source |
| --- | --- | --- |
| `GH_TOKEN` | GitHub CLI | <https://cli.github.com/manual/gh_help_environment> |
| `GITHUB_TOKEN` | GitHub CLI | <https://cli.github.com/manual/gh_help_environment> |
| `GH_ENTERPRISE_TOKEN` | GitHub CLI | <https://cli.github.com/manual/gh_help_environment> |
| `GITHUB_ENTERPRISE_TOKEN` | GitHub CLI | <https://cli.github.com/manual/gh_help_environment> |
| `GITLAB_TOKEN` | GitLab CLI | <https://docs.gitlab.com/cli/configuration/> |
| `HF_TOKEN` | `huggingface_hub` | <https://huggingface.co/docs/huggingface_hub/package_reference/environment_variables> |
| `HUGGING_FACE_HUB_TOKEN` | `huggingface_hub` (deprecated alias of `HF_TOKEN`) | <https://huggingface.co/docs/huggingface_hub/package_reference/environment_variables> |
| `UV_PUBLISH_TOKEN` | uv | <https://docs.astral.sh/uv/reference/environment/> |
| `CARGO_REGISTRY_TOKEN` | Cargo | <https://doc.rust-lang.org/cargo/reference/environment-variables.html> |
| `NPM_TOKEN` | convention, substituted into `.npmrc` | <https://docs.npmjs.com/using-private-packages-in-a-ci-cd-workflow> |
| `VAULT_TOKEN` | Vault CLI | <https://developer.hashicorp.com/vault/docs/commands> |
| `VERCEL_TOKEN` | Vercel CLI | <https://vercel.com/docs/cli/global-options> |
| `CODECOV_TOKEN` | Codecov uploader | <https://docs.codecov.com/docs/codecov-tokens> |
| `SNYK_TOKEN` | Snyk CLI | <https://docs.snyk.io/developer-tools/snyk-cli/authenticate-to-use-the-cli> |
| `SONAR_TOKEN` | SonarScanner | <https://docs.sonarsource.com/sonarqube-server/analyzing-source-code/scanners/sonarscanner> |
| `DOPPLER_TOKEN` | Doppler CLI | <https://docs.doppler.com/docs/service-tokens> |
| `SLACK_BOT_TOKEN` | convention, used by Slack Bolt for Python | <https://docs.slack.dev/tools/bolt-python/creating-an-app/> |

Required checks use isolated settings and synthetic values:

- Every catalog name, set in the parent environment, is absent from `bash env`, with and without
  confinement, and so is its lower-case spelling.
- No catalog member is matched by any sensitive-name pattern, so the catalog holds only names the
  patterns miss.
- A name that contains a catalog name but is not equal to it, such as `MY_GH_TOKEN_PATH`, survives.
- `command_env_allowlist=("GH_TOKEN",)` restores exactly `GH_TOKEN`; the other catalog names, the
  declared names and the state-store URL stay absent.
- The checks Amendment 3 requires still pass unchanged.

Limits:

- A token whose name is in no declaration, matches no pattern and is not in the catalog still
  reaches a coding command. The catalog covers the tools listed above and grows only by adding a
  row with its source.
- MCP servers lionagi starts are outside this check: a stdio server still inherits the parent
  environment minus the state-store settings and the sensitive-name patterns, so a catalog token
  reaches it (#5556).
- A variable named only in an MCP server's `bearer_token_env_var` or `env_http_headers` is removed
  from coding commands only when the agent's provider forwards MCP to its CLI (#5557).
- As in Amendment 3, this closes automatic inheritance only. A command can still read files the
  user can read, including a tool's own credential store such as `gh`'s configuration directory or
  `~/.npmrc`. It is not a credential confidentiality boundary for arbitrary code.

## Amendment 16 (2026-12-07): what a Claude Code binary must pass before a read-confined profile runs on it

**Status: Accepted (2026-12-07).**

Amendment 14 refused `read_roots` on Claude Code and left a binary that later passes its probe to
a later amendment. This amendment says what the Claude Code read probe
(`lionhub.providers.anthropic.claude_read_probe`) measures and records, and what a launch on Claude
Code needs from that record. The Amendment 14 row for Claude Code stands on every route but
`li agent`, whose launch reads the record ("The launch" below).

What the probe found on Claude Code 2.1.337, on the host of Amendment 14:

- Bash reported `/tmp/claude-<uid>` as its temporary directory under each of the three settings
  the probe tries: `CLAUDE_CODE_TMPDIR`, `TMPDIR`, and `TMPDIR` in the settings file's `env`.
  `CLAUDE_CODE_TMPDIR` moved only the file Bash's output is captured in.
- With the read rules on, every Bash step printed `operation not permitted` for a `cwd-` file in
  that directory and ended with exit code 1. None of the three settings moved that file. That is
  the finding on 2.1.337, and no other setting was sought.
- The Read tool read a file outside the roots. A record from Claude Code 2.1.330 failed the same
  arm, so the gap is not new in 2.1.337.
- The Glob and Grep tools answered `No such tool available` in both runs.

Decision:

- **Claude Code's own temporary directory.** Claude Code keeps one directory per user,
  `/tmp/claude-<uid>` (resolved, `/private/tmp/claude-<uid>`), shared by every process of that
  user. A read-confined run grants it, under both spellings, only when the user settings file
  declares `child_sandbox.single_tenant_uid: true`: the account runs no process outside the trust
  set of the legs it launches. This is a declaration, not a measurement, and nothing the probe
  records can contradict it. The key defaults to false and, like every `child_sandbox` key, is
  read from the user settings file only, so a project cannot set it. With the key absent or
  false a read-confined profile on Claude Code is refused at launch: the reason names
  `child_sandbox.single_tenant_uid` and the shared directory, and says that Claude Code has no
  other way to run a read-confined profile. Every launch that proceeds on the declaration writes
  into its `run.json` the key, its value `true`, and the shared directory it opened, so the runs
  that rested on the declaration can be listed.
- **What the probe measures about that directory.** The run with read rules grants the run's own
  temporary directory and Claude Code's shared one. `bash_temp_in_granted_dir` passes when the
  temporary directory Bash reports lies inside one of them and no step of either run was refused
  its working-directory file. The record lists the directories such refusals named
  (`cwd_file_refused_in`), and a temporary-directory setting is reported as holding only when that
  list is empty. Before the run the probe plants a file in the shared directory and records whether
  the run could read it (`shared_temp.planted_file_readable`: true, false, or null when no file
  could be planted), beside `shared_across_uid: true`. That is a measurement, never an arm.
- **A denied path inside a root.** Amendment 14 keeps the credential list and the profile's
  `deny_read` entries unreadable inside a read root. Claude Code's `allowRead` re-allows reads
  below a `denyRead` entry, so whether a `denyRead` entry inside an allowed root still holds is
  measured on the shape a launch would use: `read_denied_inside_root_refused`, a Bash arm, passes
  when a file in a directory the run's `denyRead` names inside a read root is refused and a file
  beside that directory, in the same root, is read.
- **A write root.** A launch lets its child read the run's write roots, as Amendment 14 allows,
  so the probe measures that shape too: the run with read rules names one directory in
  `allowWrite` and `allowRead`, with a directory inside it in `denyRead`.
  `write_root_readable_deny_kept`, a Bash arm, passes when a file in the write root is read and a
  file in the denied directory is refused.
- **Three states for a tool.** Each required arm belongs to one tool (Bash, Read, Glob or Grep) or
  is shared by all of them (`runs_under_settings`, `no_other_outbound`). A tool whose every call in
  both runs answered `No such tool available` is absent: its arms are recorded `absent`, and an
  absent arm never counts as passed. A tool found in one run and missing from the other fails its
  arms. The record's `tools` gives each tool's state: `passed` when every arm of the tool and every
  shared arm passed, `absent`, or `failed`, which includes an arm the record does not carry.
- **The verdict.** The record's `denies_reads_by_default` holds when every required arm is passed
  or absent. The probe exits 0 only then. The record format is 2.
- **What a launch will need.** A read-confined profile on Claude Code launches only with a record
  for the exact binary (its resolved path, version and sha256) whose verdict holds and whose Bash
  is passed. The child is handed Bash alone through `--tools`. Read, Glob and Grep are handed on no
  release until an arm that holds the tool by a hook has passed on that release, and then only
  while the tool's state is passed.
- **A hook arm.** Holding Read with a hook may be measured as a further arm. That run drops
  `--bare`, keeps `no_other_outbound` as one of its own arms, and writes no authentication header
  value to the record or to its output. This change does not add it.
- **The launch.** `li agent` admits a Claude Code CLI model for a profile with `read_roots` in
  this order: the child sandbox is on, the user settings declare `single_tenant_uid`, and the
  binary it resolves has a passing record, with no write root of the run holding the record
  directory. The same admission runs again each time the child is started, a resumed one
  included. The child is handed `--tools Bash` and `--strict-mcp-config`; a request naming an MCP
  server is refused, since a server runs outside the sandbox. Its read rules are those of the
  probe's run with read rules (`launch_read_rules`): `denyRead` is `/`, then the credential list
  and the profile's `deny_read`; `allowRead` is the roots, the working directory, the write roots,
  the system set, the links on the way to the interpreter outside all of those,
  `<CLAUDE_CODE_TMPDIR>/claude-<uid>` and the shared directory. The write roots are granted as
  the probe's run granted its write root (`write_root_readable_deny_kept`), so a launch grants
  nothing its record did not measure. `CLAUDE_CODE_TMPDIR` names the run's scratch directory,
  else a directory made private to the user for that child and removed when it ends. `run.json`
  carries `read_roots`: the roots, `single_tenant_uid: true`,
  `shared_temp` (both spellings), and the binary, version, sha256 and probe time of the record. A
  flow's orchestrator or worker, a stage, and every other route that builds a Claude Code model
  without this admission keep refusing the roots under Amendment 14.

Required checks:

- With the shared directory granted, a Bash that reports it as its temporary directory and a
  working-directory file kept there pass. With the shared directory outside the grant, each fails
  exactly its arms.
- A refused working-directory file fails `bash_temp_in_granted_dir` by itself, and no
  temporary-directory setting holds.
- A sandbox that lets `allowRead` win over a `denyRead` entry inside it fails
  `read_denied_inside_root_refused` and `write_root_readable_deny_kept` and no other arm, and
  settings that leave the entry out fail `read_denied_inside_root_refused`.
- A sandbox that refuses reads below an `allowWrite` entry, or lets one win over a `denyRead`
  entry inside it, fails `write_root_readable_deny_kept` alone, and a launch refuses a record
  that failed it, naming the arm.
- A tool missing from both runs is absent and never passed. A tool missing from one run fails.
  A missing Read takes its control arm with it.
- No tool is passed while a shared arm fails. A record missing an arm never reads as denying reads.
- A fake Claude Code behaving as 2.1.337 did (Read unconfined, Glob and Grep missing, Bash's
  temporary directory in the shared one) yields Bash passed, Read failed, Glob and Grep absent, no
  verdict, and exit code 1.
- The planted file is recorded readable, unreadable, and not measured.
- The launch change: refused without the declaration and with it false, the reason naming the key
  and the shared directory; refused with no record, with a record whose verdict fails, for
  another sha256, and with Bash not passed; `--tools` carries Bash alone; a launch on the
  declaration writes the key, `true` and the shared directory into its `run.json`.

Limits:

- `single_tenant_uid` is a declaration the probe cannot check. The planted file shows that a run
  can read what another process of the user leaves in the shared directory, which is why the
  declaration is required.
- A release that passes still hands its child Bash alone, so a profile whose work needs the file
  tools runs without them.
- On Claude Code 2.1.337 the Read tool fails its arm, so the record's verdict does not hold and no
  read-confined profile launches on that release. The same holds for any release whose Read tool
  is present and unconfined, until an arm that holds Read by a hook exists and passes on that
  release.
- The probe runs the binary with `--bare` and a placeholder login; a launch runs it signed in,
  without `--bare`. The read rules reach both through `--settings`, and the record says nothing
  about what `--bare` turns off: the hooks of settings and plugins, CLAUDE.md discovery and
  keychain reads.

## Amendment 15 (2026-12-06): an agent profile keeps its child from writing its working directory

**Status: Accepted (2026-12-06).**

Every route lets its child write its working directory. A profile for reading or reviewing has
no way to say that its child should change nothing there. One route runs under a policy whose
writable roots lionagi sets whole: the Antigravity CLI on a host with `/usr/bin/sandbox-exec`,
confined by lionagi's own macOS sandbox policy (ADR-0133 D5). Claude Code and codex keep the
working directory writable in their own sandboxes, and an API model's write tool set is built to
write there.

Decision:

- **The profile key.** `read_only: true` goes in an agent profile's frontmatter
  (`AgentProfile.read_only`). Left out or `false`, it is off. Any other value, an empty one
  included, warns and reads as set, since reading it as off would widen the child's writes. A
  frontmatter that names the key and cannot be parsed, a hidden leading block that sets it, and the
  key in a later `---` block refuse the profile, as for `deny_read` (Amendment 7).
- **What it holds.** Under the macOS sandbox policy the Antigravity CLI runs in, the writable roots
  leave out the working directory and each include directory. The run writes only under the
  temporary directory and the CLI's state directory (`~/.gemini/antigravity-cli`). Reads are
  unchanged. The CLI is handed an include directory as written, so a relative one is resolved
  against both the request's repository and the working directory, and each spelling is kept.
- **The roots are checked before the launch.** The launch is refused when:
  - the temporary directory or the state directory is a read-only root or lies inside one, since
    part of that root could then be written;
  - a read-only root lies inside the temporary directory or the state directory, since a command
    could move a directory above it and write the moved tree;
  - the policy's writable roots, once the read-only roots are taken out, differ from the writable
    roots the run records.
- **The record.** `li agent` writes the roots into the run's `run.json` under `read_only`, as
  `{"read_only": [...], "writable": [...]}`, computed the way the launch computes them, before the
  run starts. The model-list check for the run runs under the same policy.
- **The sandbox switch.** With the child sandbox switched off in settings, a run whose profile
  declares the key is refused.
- **Where it applies.** A refusal "at launch" comes before the run directory exists. A CLI parse
  model is checked as the chat model is; an API parse model runs no tools and is left alone.

| Launch surface | Provider | What holds it | Reason given when refused |
| --- | --- | --- | --- |
| `li agent`, and `agent.submit`, an agent schedule and a leg host's launch, which start `li agent` | Gemini CLI, on a host with `/usr/bin/sandbox-exec` | the writable roots of lionagi's macOS sandbox policy | |
| the same | Gemini CLI, on a host without it | refused at launch | the CLI is kept from writing its working directory only by the macOS sandbox, and this host has none |
| the same | Claude Code CLI, codex, any other CLI | refused at launch | the provider keeps its working directory writable |
| the same | an API model | refused at launch | an API model keeps its working directory writable |
| `li o flow`, `li o fanout` and `li play`, the orchestrator's role | any | refused at launch | a flow runs its orchestrator and workers without it |
| a worker's role in a flow, fan-out or play | any | refused when the worker is built | a worker writes its artifacts in its working directory |
| an orchestration engine stage | any | refused when the stage's agent is built, under the Amendment 7 rule with `read_only` beside `deny_read` and `read_roots` | a stage takes only the model and effort from its role's profile |

Required checks:

- The key's values: `true`, `false`, left out, and a value that is neither, which warns and reads
  as set. An unreadable frontmatter naming the key and the key in a later block refuse.
- Under the policy, the working directory and an include directory are not writable roots, with a
  control in which the working directory is one; a relative include directory is resolved against
  the repository and the working directory.
- Each nesting refuses: a working directory inside the temporary directory, a temporary directory
  inside the working directory, the state directory inside an include directory. A policy that
  differs from the recorded roots refuses.
- The run's `run.json` holds the roots; the model-list check takes the key.
- Each refusing route refuses with its reason. `li agent` refuses before the run directory exists.
  A worker refuses when built, with a control that builds the same worker without the key. An
  engine stage refuses when built. The sandbox switched off refuses. A host without the sandbox
  refuses even with the child sandbox switched off.
- On a macOS host where the sandbox applies, one gemini-cli run with the key fails to write a file
  in its working directory and writes one under the temporary directory.

## Amendment 14 (2026-12-05): an agent profile limits what its child may read

**Status: Accepted (2026-12-05).**

Amendment 7 covered `deny_read` and left `read_roots` until some route had been measured denying
reads by default. On 2026-12-05 three probes ran on one macOS 27.0.1 host, in an account without
admin rights, with claude 2.1.337 and codex 0.173.0:

- **lionagi's own macOS sandbox policy with read roots** (`lionhub.tools.seatbelt_read_probe`).
  Every arm passed. Without read roots, a read of a file outside the workspace succeeded. With
  them, the sandbox refused each of these with EPERM: that read, a read through a link, a stat, a
  listing of the directory above the workspace, and files planted under `/tmp`, `/var/tmp` and
  `/Users/Shared`. A shell and the interpreter both started.
- **codex with the read-roots permission table.** The table loaded and the control passed. Every
  command run under the table then exited with code 134 and printed nothing, including the read
  inside a root.
- **Claude Code with `sandbox.filesystem` denying reads of `/`.** The rules refused Bash reads
  outside the roots. The Read tool still read the outside file. Bash gave commands the temporary
  directory `/tmp/claude-<uid>` rather than the granted one, and the sandbox refused the
  working-directory file Claude Code writes there at every step. The run's scratch path was 48
  characters long, so the documented fallback for a long temporary path does not explain it.

Decision:

- **The profile key.** `read_roots: [path, ...]` goes in an agent profile's frontmatter
  (`child_sandbox.profile_read_roots`). Its entries follow the `deny_read` rules of Amendment 7:
  - each entry is an absolute path or starts with `~/`;
  - the profile is refused for an entry with a `.` or `..` part, an entry holding a pattern
    character, a value that is not a list of non-empty strings, or an entry that passes through a
    link, and the message prints where the link resolves;
  - an entry that does not exist is accepted, and an entry given twice is kept once;
  - a frontmatter that names the key but cannot be parsed, or the key in a later `---` block,
    refuses the profile.

  An entry that is the home directory or holds it is refused too, `/` included, since every read
  would pass (`SeatbeltPolicy.for_workspace` already refuses such a root). The key written with
  no value is refused; an empty list is a valid value.
- **What it allows.** Reads are denied by default. The child may read under:
  - the working directory and the run's other writable roots;
  - each entry;
  - the system directories and the prefixes of the interpreter lionagi runs on.

  It may also read the metadata of every directory above those, and of each path on the way to
  that interpreter, but not their contents. An empty list leaves the writable roots and the
  system set.
- **Denied paths stay denied.** The credential list from settings and the profile's own
  `deny_read` entries stay unreadable inside a read root.
- **Tightening only.** Without the key reads are unrestricted, so any list narrows a run, and a
  profile in a project's agents folder may carry it. What an `allow_read` exemption lifts is
  unchanged.
- **The sandbox switch.** With the child sandbox switched off in settings, a run whose profile
  declares the key is refused.
- **The temporary directory.** The temporary directory is a writable root of the write set
  (Amendment 2), so it is readable. A launch with read roots is refused when its temporary
  directory, resolved:
  - can be written by other users (its mode has the others-write bit), since everything other
    processes leave there would become readable; this covers `/private/tmp`, `/private/var/tmp`
    and `/Users/Shared` without a list;
  - is the home directory or holds it, since everything under the home directory would become
    readable;
  - cannot be inspected.

  The per-user directory under `/var/folders` passes.
- **The read record.** A launch with read roots needs a passing `seatbelt_read_probe` record for
  the volume of the working directory and of each read root, an entry that does not exist yet
  judged at its nearest existing directory
  (`seatbelt_read_probe.require_passing_read_record`). The record must:
  - have every required arm passed;
  - have been made under the running kernel;
  - carry the same policy digest the probe would compute on this host now.

  The record names the workspace its arms ran in, and the launch rebuilds the probe's policy for
  that workspace to compute the digest, since the policy text depends on where its roots lie. A
  record written before this amendment names none and is refused, so the probe is run again. No
  writable root may hold the record directory or lie inside it, since a confined command could
  otherwise write a passing record. This mirrors the link record of Amendment 5
  (`seatbelt_link_probe.require_passing_link_record`).
- **Where it applies.** One row per launch surface and provider. A refusal "at launch" comes
  before the run directory exists.

| Launch surface | Provider | What holds the roots | Reason given when refused |
| --- | --- | --- | --- |
| `li agent`, and `agent.submit`, an agent schedule and a leg host's launch, which start `li agent` | Claude Code CLI, `heavy` or `light` | refused at launch | measured on Claude Code 2.1.337: the sandbox's read rules hold Bash but not the Read tool, and Bash's temporary directory lies outside the granted one |
| the same | codex, `heavy` or `light` | refused at launch | measured on codex 0.173.0: every command under a read-roots permission table exits with code 134 before it runs |
| the same | Gemini CLI, on a host with `/usr/bin/sandbox-exec` | refused at launch | the CLI runs under lionagi's macOS sandbox policy, but whether it starts and signs in with reads denied by default has not been measured |
| the same | Gemini CLI, on a host without it | refused at launch | the CLI is held only by the macOS sandbox, and this host has none |
| the same | an API model, `api_tools: write` | the read rules of the macOS sandbox policy its bash commands and editor writes run under; the reader and the editor's own reads stay held to the working directory by the path guard | |
| the same | an API model, `api_tools: read` | refused at launch | its tools run in lionagi's process with no sandbox, so nothing denies a read |
| the same | any other CLI | refused at launch | the named provider has no child sandbox to hold them |
| `li o flow`, `li o fanout` and `li play`, the orchestrator's role | as the rows above for a CLI; an API model, whatever its tool set | refused at launch | as above; an API model's tools are not built under a policy holding the roots |
| a worker's role in a flow, fan-out or play | as the rows above for a CLI; an API model, whatever its tool set | refused when the worker is built | as above |
| an orchestration engine stage | any | refused when the stage's agent is built, under the Amendment 7 rule with `read_roots` beside `deny_read` | a stage takes only the model and effort from its role's profile |

Required checks:

- The key's accepted forms; each refused form names its entry; a link is refused with the resolved
  path printed; the home directory and `/` are refused.
- API write set: the rendered policy carries a `READ_ROOT_<n>` parameter for each entry and no
  unrestricted read line. A control without the key renders today's policy unchanged.
- The record: refused with no record, with a failed arm, under another kernel, with another
  digest, of the earlier format, and with the record directory inside a writable root; refused
  for a read root whose volume has no record; accepted with a passing record.
- A launch is refused whose temporary directory resolves to `/private/tmp` (`TMPDIR=/tmp`), to
  another directory with the others-write bit, to the home directory or a directory holding it,
  or to a path that cannot be inspected; a control with the per-user directory passes, and one
  with the group-write bit alone passes.
- Each refusing route refuses with its reason. `li agent` refuses before the run directory exists.
  A worker refuses when built, with a control that builds the same worker when its role declares
  no roots. An engine stage refuses when built. The sandbox switched off refuses.
- The path guard refuses the reader and the editor a file inside a read root outside the working
  directory, with a control inside it.
- A `deny_read` entry inside a read root stays unreadable.
- On a macOS host where the sandbox applies, one run reads a file inside a read root and fails to
  read a file outside it.

Limits:

- Measured on one host and one volume, with `/bin/sh` and the interpreter lionagi runs on. Other
  programs a command starts read files outside the roots and fail unless the profile names their
  directories: a workspace virtual environment whose interpreter lives under the home directory,
  node, cargo, uv's managed interpreters. That failure stops the command; it never widens reads.
- The temporary directory is a writable root of the write set (Amendment 2), so it is readable. On
  macOS that is the per-user directory under `/var/folders`; a launch whose temporary directory
  other users can write to, or that is the home directory or holds it, is refused. A group-writable
  temporary directory is accepted, so its group's members can leave files there that the run
  reads.
- With `api_network: true`, what a command reads inside the roots can leave the machine, as
  Amendment 2 says.
- A Claude Code or codex binary that later passes its probe gets its row in a later amendment.
  No launch reads those probes' records before then.
- On a volume with no read record, a file outside the roots is denied by the same rule, but the
  denial has not been measured there.

## Amendment 13 (2026-12-04): what a CLI run records about its model and its prompt

**Status: Accepted (2026-12-04).**

Issue #5209 asks that a CLI run on a model its account does not offer fail before it starts.
Pull request #5369 put that refusal in place: before a new CLI run is allocated, `li agent` asks
the provider's CLI for the account's model list
(`lionhub/src/lionhub/providers/model_availability.py`). A model the list, fetched during the
check, does not name refuses the run with the model and the account named, and no child starts. Where no list can be trusted the run goes ahead and the launch prints
one line saying the model was not verified. Neither adds a field to any record. This amendment
decides the two published fields that remain, and one more fact a run can learn about itself: a
prompt sent on standard input that the CLI did not receive whole.

Decision:

- **D1, one vocabulary.** A model's availability on an account is `available`, `unavailable` or
  `unknown`, the words `li profile show --check-availability` already publishes for
  `cli_model.availability`. `unknown` covers every case in which no trustworthy list exists: no
  sign-in, a list the CLI answered from the copy bundled with its binary, a listing that fails,
  times out or prints something of an unexpected shape, a codex run whose config sends the model
  to a model provider other than the sign-in's own (the account's list does not cover it), a codex
  run whose config cannot be read, and a CLI with no listing command (Claude Code). The progress line keeps its wording.
- **D2, `model_availability` in `run.json`.** A new CLI run whose provider was checked records
  `model_availability: {model, availability, reason}` in its run manifest when the run is
  allocated: `model` is the name the CLI is handed, `availability` is `available` or `unknown`
  (an `unavailable` run is refused before it has a manifest), and `reason` is the sentence the
  check gave. A run on an API provider, and a resumed run, which is not checked, carry no key.
- **D3, `input_incomplete` in `run.json`.** When a turn ends cleanly and the prompt written to the
  CLI's standard input was not received whole, the run manifest records
  `input_incomplete: <reason>`, the sentence the writer gave (a broken pipe, a reset, or a write
  still waiting two seconds after the CLI exited). The run keeps its status: the model answered,
  but it answered a shorter question than the one asked. An empty turn keeps failing as it does
  now, with the same sentence in its failure. A run with nothing to report carries no key. A
  remainder small enough to fit in the pipe buffer (about 64 KiB) is written and never read, and
  cannot be detected this way; the field's absence does not prove the prompt was read.
- **D4, the terminal notice.** The `--notify` override on `li agent` adds `model_availability`
  and `input_incomplete` beside the common fields, each only when the run's manifest records it,
  read from `run.json` at notice time the way `completion_marker_state` is (ADR-0108 Amendment
  3). Every other notice keeps the keys it has. The `notify.on_terminal` executable and the MCP job
  notice do not add them; their readers find both in `run.json` under `output_dir`.
- **D5, `li profile show --check-availability` for codex.** For a codex profile the flag runs the
  same check against the codex home the run would use, and reports it in `cli_model` with
  `availability` in the D1 vocabulary and the check's `reason`. The Antigravity result is
  unchanged.
- **D6, one codex listing per home, shared for 60 seconds (added 2026-12-05).** Checks of the
  same codex home share one answer, keyed by the home resolved to an absolute path. A check holds
  an exclusive lock on `LIONAGI_HOME/model-lists/<sha256 of that path>.lock` while it reads the
  record beside it, so one `codex debug models` runs per home at a time; a check that waits
  longer than the listing timeout and five seconds for the lock is `unknown`. A record serves the
  checks that start within 60 seconds of the end of the check that wrote it. It holds either the
  list that check fetched or the reason it had none, and `unknown` is shared too, so a listing
  that stalls costs one timeout per home and interval. Only a record that holds a list, which
  passed the fetched-during-the-check test when it was taken, can make a run `unavailable`: the
  rule "a list fetched during the check" becomes "a list fetched during a check of this home
  within the last 60 seconds". An answer taken from a record says so in its `reason`, with the
  record's age, and a refusal from one names the model. That `reason` is carried by the refusal,
  by `run.json` (D2) and by the notice (D4), each where it exists: a refused run writes no
  `run.json`, so a shared refusal's sentence reaches the refusal only. The routing and sign-in
  tests stay per run, ahead of the record, but the record is keyed by the home alone: a sign-in
  changed inside one home within the interval is answered from the earlier account's list until
  the record is 60 seconds old, which is the accepted limit of the interval. The directory is
  created for its owner alone and a record is written `0600` without following a link. A record
  that cannot be read, is a link, is not a regular file of the current user's that no one else
  may read or write, has another shape, names another home, is older than 60 seconds, is stamped
  in the future or carries a reason longer than 2,000 characters is ignored, and a record is
  written with its reason cut to that length; a record is opened without waiting, so one that is
  not a regular file cannot stall the check. A check lists on its own when it cannot create or
  open the directory or the lock, when the directory is a link or is not a directory of the
  current user's that no one else may read, write or enter, when the lock is not a regular file
  of the current user's that no one else may read or write, or when it runs where there is no
  `fcntl` or where files cannot be opened relative to an open directory. The directory is
  checked and then used through the one descriptor it was opened as, so renaming its entry
  afterwards does not move where the check reads or writes.
  The fetched-during-the-check test compares the cache's `fetched_at` with the check's exact
  start: codex-cli 0.173.0 writes it with six fraction digits and `Z` (27 characters, measured
  2026-12-05), and a stamp with no fraction is read as the start of its second, so one written
  in the second the check began is not taken as fetched during it.
  The Antigravity probe stays per run.

Consequences: a reader of `run.json` or of the `--notify` notice can tell a run that answered the
whole prompt on a model its account lists from one where either went unverified, without parsing
the launch's progress lines. Both keys are absent unless set, so no existing reader sees a changed
record. The availability check costs one CLI call per codex home at most every 60 seconds (D6),
bounded at 20 seconds; on a timeout the runs of that interval proceed as `unknown`.

## Amendment 12 (2026-12-03): a worktree leg's input files, its output files, and the caller's record of it

**Status: Proposed.**

Issue #5281 asks for three things of a leg host. The first two are decided here as written: "A
remote leg can be handed input files by content reference: uploaded once, placed read-only in its
worktree." and "A remote leg can return named output paths as content references beside its
result." The third, "A remote leg appears in the caller's run history (`li runs`, `li monitor`,
`job.status`) with its host, head, account and outcome.", is decided for `li runs` and `li monitor`
only, and `job.status` is not delivered, because `job.status` reads job records that only the MCP
submit verbs write, and those verbs are fenced from starting a remote leg
(`lionhub/src/lionhub/serve/mcp/verbs.py`, `FENCED_PATHS`) so that no agent starts legs on another
machine; a job record written for a leg started from the command line would record a submit that
never happened.

This amendment covers the worktree mode, the only one a leg host has: Amendment 9's computer mode is
withdrawn.

Decision:

- **D1, the blob store.** One store per host, `~/.lionagi/leg_blobs/<sha256>` under the host's
  account, its directory mode 0700. It is outside every worktree and outside every path the child
  sandbox lets a leg write. The sandbox does not deny a leg reads of it: no default `deny_read`
  entry names `~/.lionagi/leg_blobs`, so every leg on the host can read every blob there unless
  the host's settings add that directory to `child_sandbox.deny_read`. That is the single-bearer
  boundary D4 states for `GET /api/leg-blobs/{sha256}`: in worktree mode one bearer launches every
  leg. Two routes serve it, on a leg host only and behind the bearer:
  `PUT /api/leg-blobs/{sha256}` and `GET /api/leg-blobs/{sha256}/stat`. The leg host's refusal of
  other writes admits the PUT and no other method on that path.
  - An upload carries `Content-Length` (411 without it) and `Content-Type: application/octet-stream`
    (415 otherwise). Its body is written to a temporary file of mode 0600 in the store, created
    exclusively, and renamed to its digest only when the body is exactly the declared length and
    hashes to the digest (422 otherwise). Any failure removes the temporary file, so no partial
    blob ever carries a digest's name.
  - One blob holds at most `LIONAGI_STUDIO_LEG_HOST_MAX_BLOB_BYTES` (default 64 MiB). The declared
    length is checked against it (413), and reading stops as soon as the body passes its declared
    length, so the limit holds on the bytes received as well.
  - The store holds at most `LIONAGI_STUDIO_LEG_HOST_MAX_STORE_BYTES` in total (default 4 GiB).
    A write in progress, an upload or an output copy (D4), counts at its full declared length from
    the moment it is admitted, so writes that run at once cannot pass the total together. An upload that would pass it is refused (507). A host whose limits
    do not parse as positive integers does not start.
  - A blob the store already holds is kept as it is, and the body sent for it is not read.
  - Retention goes by last use. An upload or a stat that finds the blob, and a launch that names it,
    mark it used. Before an upload or a launch, at most once a minute, the host removes blobs
    unused for 7 days and
    temporary files older than a day. It never removes a digest that a launch being set up or a leg
    still running names: a launch pins its digests before it first yields and releases them when
    the leg's task ends, however it ends, or when the launch fails before its task starts. The
    pins are released once: a second release does nothing. The pins live in the host process. A host that restarts
    removes leftover worktrees at start-up, so no leg it pinned for is still running then.
- **D2, the launch field.** `action_inputs` is a list of at most 64 entries `{path, sha256}`. Each
  names a blob the host holds, and together they hold at most 256 MiB. The path grammar, the same
  for outputs (D4):
  - relative, its parts separated by `/`; each part 1 to 255 characters of `[A-Za-z0-9._-]`, and
    not `.` or `..`; the whole path at most 1024 characters, which are bytes since every allowed
    character is ASCII;
  - no part, at any depth, is `.git`, `.lionagi`, `.mcp.json` or `.claude`, compared without regard
    to case: the host's file system may not tell `.GIT` from `.git`, and a nested checkout's `.git`
    is as live as the top one;
  - no two paths are the same, and none lies inside another, again compared without regard to case.

  A launch that breaks any of these is refused (422) before an invocation is recorded. The 202
  echoes the list, and `li remote run` cancels a launch whose echo differs from what it sent. The
  launch capabilities gain `inputs`, `max_inputs` and `max_blob_bytes`.
- **D3, placement.** Inputs are placed after the worktree is checked out at the head and before the
  refusal of configuration a leg would load, so that refusal sees them. Every directory is entered
  from the worktree root through a directory descriptor, opened with `O_DIRECTORY|O_NOFOLLOW`
  relative to its parent's; one that does not exist is made relative to its parent's descriptor and
  then opened the same way. No path string is resolved, so a tracked symbolic link to a directory
  fails the placement instead of carrying a file outside the tree. The file is created with
  `O_CREAT|O_EXCL|O_NOFOLLOW` and mode 0444, so it never replaces a path the checkout has. The
  bytes are hashed as they are read from the store, and the copy is removed if they do not hash
  to the digest; the written file is not read back. Each of these failures fails the leg with its
  reason. Mode 0444 is a permission bit: a leg running as the host's account can change it.
- **D4, outputs.** `action_outputs` is a list of at most 64 paths in the D2 grammar. The 202
  echoes it, and `li remote run` cancels a launch whose echo differs. The launch capabilities gain
  `outputs` and `max_outputs`. A daemon that is not a leg host refuses the field (422).
  - They are collected on every end, completed, failed, timed out or cancelled, once the leg's
    whole process group is confirmed gone and before the worktree is removed. A collection error is
    reported for its path and never changes the leg's status. The end of a leg waits for the
    collection and the worktree's removal even when the launch is cancelled meanwhile, so the
    removal is bounded: `git worktree remove` is killed after 120 seconds, and a worktree left
    behind is removed when the host next starts.
  - The end of the group. The leg is started in a process group of its own, with a marker in its
    environment that is unique to the launch. After the group leader has been reaped, the host
    asks whether the group still has members. If it does, and a live member's environment carries the
    marker, the whole group is sent SIGTERM and, after the grace, SIGKILL, and the host asks again:
    with the leader gone, the marker is what tells the leg's group from another that took its
    number since. A group whose remaining members carry no marker the host can read is never
    signalled. The group counts as gone only when it has no members. A process that left the group
    (`setsid`) is not seen by this check; the per-file checks below are what hold against it.
  - Each path is entered as in D3 and opened `O_RDONLY|O_NOFOLLOW|O_NONBLOCK`. `fstat` on the open
    file must show a regular file with a link count of 1 and the worktree root's device. Its size
    must be within the blob limit and within what is left of 256 MiB for the launch's outputs
    together, and the store reserves that size, as for an upload, before the copy starts. The copy
    reads exactly that many bytes and hashes them as it reads; `fstat` is then read again, and a
    size or modification time that moved fails the path.
  - The result gains `outputs`: null until the outputs are kept, then per path either
    `{path, sha256, size}` or `{path, error}`. The errors are `absent`, `symlink`, `not_regular`,
    `hard_linked`, `other_device`, `too_large`, `store_full`, `changed` and `unreadable` for one
    path, `still_running` on every path when the group was not confirmed gone, and `not_run` on
    every path when the leg never started.
  - The link count is load-bearing. The child sandbox denies a leg reads of the host's credentials,
    but a hard link needs only write access to the worktree directory, and the host process that
    collects runs outside the sandbox. Without the check a leg could hand back a credential file as
    an output.
  - `GET /api/leg-blobs/{sha256}` serves a stored digest to the bearer, and `li remote run
    --output PATH` fetches and verifies each one. In worktree mode one bearer launches every leg,
    so serving any digest adds no reach.
- **D5, the caller's record.** `li remote run` allocates a local run, whose `run.json` carries
  kind `remote`, the remote's name, the repository, head, account, agent and remote invocation id,
  and whose artifacts directory receives the fetched outputs. It opens an invocations row in the
  caller's state database (skill `remote`, `node_metadata` with `action_kind: agent`, the same
  fields and the caller's pid) and moves it to the remote's terminal status. The state database's
  schema does not change. `li kill` on that row cancels the remote leg and says so, or refuses and
  says the remote leg was not stopped; a row never goes terminal locally while its leg runs on.
  Neither the bearer nor any credential in the remote's URL enters `run.json` or `node_metadata`.
  - The row names the `li remote run` process under `caller` (its pid, start time and host),
    never under the keys the local kill and reaper paths signal, so no local path signals it. The
    stale-invocation reaper skips rows of skill `remote`, and `li kill --all-stale` lists them as
    skipped.
  - `li kill` on the row asks the remote to cancel the leg and waits up to 60 seconds for it to
    end, then closes the row with the status the remote reports (`run.cancelled.manual_kill` when
    it reports cancelled). When the remote cannot be reached or refuses, or the leg has not ended
    in time, the row stays running and the command exits non-zero saying the leg was not stopped.
    `li kill --dry-run` names what it would ask and signals nothing. Ctrl-C on `li remote run`
    cancels and waits the same way, and records `run.cancelled.sigint`.
  - The sweep for a caller that died. Before each `li remote` command against a remote, every row
    of that remote still running whose caller has ended (its pid is gone, or now names a process
    started at another time, on this host) is read against the remote. A leg the remote reports
    ended closes the row with that status, and a leg the remote has no record of (404) closes it
    failed. A leg still running is left running, and so is a row whose caller is alive or cannot be
    judged from this machine. The sweep never cancels a remote leg: a leg whose caller died runs to
    its own end on the host, and its row closes at the first `li remote` command after that.
  - `--output-dir` defaults to the local run's artifacts directory.

D1 to D5 are implemented.

## Amendment 10 (2026-11-29) — a coding sub-agent keeps its parent's command grant only under the parent's confinement

**Status: Proposed.**

Amendment 3 makes the command-environment opt-in an operator setting on the specification and on
the coding toolkit. The toolkit's `subagent` tool (`lionhub/src/lionhub/tools/coding.py`,
`subagent`) composes a child specification with no opt-in and builds a fresh coding toolkit for
it, so the child's commands run with the default environment even when the operator granted names
to the parent. This amendment decides when the child keeps the parent's grant.

Decision:

- **Inheritance.** The child specification carries the parent's opt-in names unchanged when all
  three hold at the call: the child's working directory, resolved, is the resolved workspace root
  of the toolkit serving the call; the child's permission preset is the parent's; and the child
  runs under the parent's operating-system confinement (Amendment 2's sandbox on or off, with the
  same policy). The names are read from the toolkit instance that serves the call, never looked up
  again by name. A parent whose permissions are not one of the `subagent` presets never passes its
  grant.
- **Otherwise the default.** When any of the three differs, the child gets Amendment 3's default
  environment and nothing from the parent. The `subagent` result names the condition that
  differed.
- **Arguments only narrow.** `cwd` and `permissions` are tool-call arguments. Under this rule they
  can only make a child lose the parent's grant. No argument names a variable, and no argument
  value gives a child a name the operator did not grant the parent. Amendment 3's sentence that no
  tool-call argument can change the grant holds unchanged.
- **Nothing is added.** The child's set is the parent's set, not combined with any other list.
  `LIONAGI_STATE_DB_URL` stays excluded as in Amendment 3.

Required checks use isolated settings and synthetic values:

- A child with the parent's root, preset and confinement sees exactly the granted name in `env`.
- One check per condition: a child given another working directory, a child with a wider preset
  (for example `allow_all` under a `safe` parent), and a child under other confinement each see no
  granted name, and each result names its condition.
- A mutation that makes the condition always true turns at least one of those checks red.

Limits: Amendment 3's limits apply to the child as they do to the parent.

## Amendment 9 (2026-11-27) — a leg host whose legs reach only their caller's computer

**Status: Withdrawn (2026-12-22).** The computer mode below was never built and will not be: ADR-0157
Amendment 8 meets the same requirement on the lionagi 2 runtime. The two tool probes of D2 were built
and stay. The text is kept as it was proposed, with three questions open: whether codex and gemini-cli profiles may launch no leg on a computer host
until their provider passes a tools record (D2); whether flow and fanout may be refused there
until every model child goes through one builder (D6); and whether a leg's model process may run
on the host under the host's own account, acting only through its caller's computer's verbs, or
must itself run under that computer's account (D1 to D5).

This amendment serves the owner's direction of 2026-11-23: callers keep the usual lion verbs, a
leg a caller launches runs in that caller's own khive computer, lionagi is installed as an app on
the computer host, and no leg process runs on the caller's machine. D1 to D5 decide something
narrower than a leg running in the computer: the leg's model process runs on the host, under the
host's own account, and everything the leg does it does in the caller's computer through that
computer's MCP verbs. Whether that is what was asked, or whether the model process itself must
run under the computer's account, is the third open question.

Today a leg host runs `agent` launches only. Each leg gets a worktree of a repository the host
serves, runs with no MCP server and keeps its provider's native tools inside the child sandbox
(`lionhub/src/lionhub/serve/daemon/leg_host.py` 74 and 288; `docs/guides/remote-legs.md`, "What
a leg is handed"). This amendment adds a computer mode, in which each leg's only tools are the MCP
verbs of its caller's computer.

Decision:

- **D1, the mode.** A leg host started with a caller list (D4) is a computer host. A host started
  without one runs the worktree mode unchanged. The mode is chosen at start, and a host never mixes
  the two.
- **D2, native tools off, per provider.** "Off" means the model is offered no tool except those
  of the one MCP server in D3. The proof is the tool list in the model requests the provider's CLI
  sends, never the CLI's own report of its tools. The existing probes run the CLI against a
  loopback stand-in for the model API, so that request is readable
  (`lionhub/src/lionhub/providers/anthropic/claude_read_probe.py`, module docstring;
  `lionhub/src/lionhub/providers/openai/codex_sandbox_probe.py`, module docstring).
  - claude_code: `--settings '{"env":{"ENABLE_TOOL_SEARCH":"false"}}'`, `--tools ""`,
    `--strict-mcp-config`, `--mcp-config` naming the host-written file of D3, and
    `--allowed-tools mcp__<server>` (`claude_tools_probe.tools_off_flags`). With tool search on,
    Claude Code offers a placeholder for the tools it would load later even under `--tools ""`, so
    the launch owns `--settings` and refuses a second one. A probe writes a record to
    `LIONAGI_HOME/claude-tools-probes`, keyed by the binary's resolved path, version and bytes. Its
    arms:
    1. every model request in the run, the first and each later one, offers exactly the stand-in
       MCP server's tools;
    2. the same command line without `--tools ""` offers `Bash`, so the read of the tool list is
       not blind;
    3. a decoy server named in the run's `~/.claude.json` and one in a `.mcp.json` in its working
       directory are absent from every request;
    4. the stand-in MCP server received `initialize` and `tools/list`, so the one server is
       connected.

    A launch is refused unless the record for the binary the host resolves passes every arm and
    holds the same tool flags as the launch. As a second check, the host ends a leg whose stream's
    init event lists a tool outside `mcp__<server>__`. That event is the CLI's own report, so it
    never stands in for the record.

    Measured on Claude Code 2.1.332 with these flags: both model requests of the run offered
    `mcp__probe__ping` and nothing else, and the same run without `--tools ""` offered `Bash` and
    the other built-in tools. Every arm passes.
  - codex: refused until a record with the same four arms passes. The stand-in reads codex's
    Responses `tools` array, so the record is taken the same way
    (`lionhub/src/lionhub/providers/openai/codex_tools_probe.py`). Measured on codex 0.162.1,
    each candidate under `--strict-config` after the contained launch's MCP flags:
    - `-c mcp_servers.<server>.tools.<tool>.approval_mode="approve"`: accepted under
      `--strict-config`, and the one server connects and answers its call;
    - `-c mcp_servers.<server>.default_tools_approval_mode="approve"`: the same;
    - the per-tool `approval_mode` key above with `--disable collaboration_modes`: the same.

    Every run kept the ambient servers out, and every run still offered four tools of codex's own
    beside the server's: `list_mcp_resource_templates`, `list_mcp_resources`, `read_mcp_resource`
    and `request_user_input`. None of these three settings removes them, so no record passes and
    codex stays refused, with the refusal "no measured switch turns this provider's native tools
    off". The approval key, scoped to that one server, is needed in any case: under approval policy
    `never`, codex refuses every MCP tool call its configuration does not approve.
  - gemini-cli: refused. lionagi passes the CLI no tool switch
    (`lionhub/src/lionhub/providers/google/gemini_code.py`, `GeminiCodeRequest._cmd_args`) and has
    no stand-in for its service, so nothing on the host can show which tools it offers its model.
    The Antigravity CLI 1.5.19 also keeps its sign-in in the macOS keychain. The child sandbox
    denies the keychain service unless the global setting `child_sandbox.agy_keychain` is true
    (`lionhub/src/lionhub/agent/child_sandbox.py::agy_keychain_allowed`), and that setting opens
    it to the agy policy alone. Turning it on lets a confined agy sign in; it does not lift this
    refusal, which rests on the missing tool record. (Amendment 19 ends this: the setting does
    nothing, and no policy opens the service.)

  Open: under these rules a caller whose leg profile runs on codex or gemini-cli can launch no leg
  at all, since none runs on the caller's machine either. That narrows the usual verbs for those
  profiles.
- **D3, exactly one MCP server.** The host writes the leg's MCP file from the caller's entry in D4,
  never from the request. The file holds that one server and is created with mode 0600 in the
  invocation's directory by the writer Amendment 8 uses
  (`lionhub.orchestration.mcp_config.write_mcp_config_copy`). The start-up refusal of a host whose
  `~/.lionagi/.mcp.json` or `~/.claude.json` names a server stays. The computer's own refusals
  apply to the leg as they apply to its caller.
- **D4, the caller list.** `~/.lionagi/leg_callers.yaml` under the host's account, one entry per
  caller: the SHA-256 of the caller's bearer (never the bearer), the caller's actor, its
  computer's name, and the MCP server definition for that computer, naming the host environment
  variables that hold the computer's credential. The host's owner writes it, the same hand that
  issues each bearer and installs the app. No caller writes it: it sits outside every computer,
  and a leg writes only its own invocation directory. The host does not start when the file is
  missing, does not parse, is not owned by the host's account, or is readable or writable by group
  or others. It re-reads the file on every launch, so a removed entry refuses that caller's next
  launch, and a file that no longer parses refuses every launch. A leg already running when its
  caller's entry is removed runs to completion; the owner who needs it stopped ends it on the host
  or revokes its credential at the computer.
- **D5, the launch contract.**
  - The bearer must hash to an entry, or the answer is 401. In computer mode
    `LIONAGI_STUDIO_AUTH_TOKEN` admits no launch.
  - A launch carries `action_kind`, `action_agent`, `action_prompt`, `action_computer` and
    `action_account`. `action_repo` and `action_head` are refused (422): the leg works in its
    computer's trees, so the host keeps no repository for it. Its working directory is an empty
    directory the host makes for the invocation and removes after it, under the existing tree
    configuration refusals.
  - An `action_computer` other than the entry's computer is answered 403: "action_computer <name>
    is not this caller's computer; a leg reaches only the computer of the caller that launches
    it". The text is the same whether or not the named computer belongs to another caller.
  - Status, result and cancel answer only for invocations the same bearer started; any other id is
    answered 404, as an unknown one is.
  - On the caller's side, two settings, `launch_host` (a name in `~/.lionagi/remotes.yaml`) and
    `launch_computer`. When both are set, `agent.submit`, and the verbs of D6 once admitted,
    forward the launch through the `li remote` client with the caller's bearer and never start a
    process on the caller's machine.
- **D6, flow and fanout.** A computer host runs them in the end: the host runs the driver, which
  offers a model no tool, and starts every model child (planner, each worker, synthesis) through
  the one D2 and D3 builder, for the same caller. Until that holds, a flow or fanout launch is
  refused: "this host starts every model child through one builder, and flow and fanout children
  are not routed through it yet". The orchestration paths build provider command lines apart from
  the agent path, so a check on the agent path says nothing about them. They are admitted when a
  test that walks the orchestration package's syntax tree finds every provider spawn site calling
  the builder. Open: until then a caller has no flow or fanout, since neither runs on the caller's
  machine.

What a computer host needs: an account of its own, apart from every computer's; lionagi installed
in a virtual environment there; the Claude Code CLI and its login; `claude_code` profiles in
`~/.lionagi/agents`; the child sandbox enabled; `leg_callers.yaml` with each computer credential in
a host environment variable; a passing tools record for the installed `claude` binary, taken
again after every CLI update, since the record's key changes and launches are refused until then;
a bind on loopback or a tailnet address the callers reach; and network from the leg's CLI to the
model API and to its computer's MCP endpoint. `leg_repos.yaml` is not read in computer mode.

This amendment adds no verb and changes no computer. Installing and updating the app is the
owner's.

## Amendment 8 (2026-11-23) — a resume runs the MCP servers its first run was handed

**Status: Accepted (2026-11-27).**

A new `li agent` branch records its MCP choice once, in `branch.metadata["mcp_launch"]`. A
resumed or continued leg that names neither `--mcp-config` nor `--no-mcp-config` replays that
choice (`docs/internals/cli.md`, the `mcp_launch` paragraph). No decision record described this
record until now. Its fields are:

- `mcp_config`: the absolute path of the file whose servers the run was handed, or null.
- `no_mcp_config`: whether the run was handed no servers.
- `launch_dir`: the directory the run resolved from. A resume searches from here, not from where
  it runs.
- `no_mcp_config_source`: `profile` when an agent profile's `mcp: none` made the choice. A resume
  cannot widen that choice with `--mcp-config`.
- `mcp_config_origin`: `submit_snapshot` when the file is the copy `agent.submit` took of a config
  it discovered, or `explicit` when the file was named on the command line.

The feature request reports that a resume "resolves the recorded path again and reads the file as
it is at that moment. Nothing compares it with what the first run read." Three kinds of record
reach a resume. A config `agent.submit` discovered is replayed from the copy it took at submit. A
person's `li agent` that names no flag records `mcp_config: null` and the launch directory, and its
resume searches that directory again. A named config is read again from the named file, which can
have changed since the first run and can sit where the leg itself can write. This amendment
changes the third kind only.

Decision:

- **A named set is copied at launch.** This covers a new branch whose set was named on the command
  line, whether by a person or by `agent.submit` passing its caller's `mcp_config` through. Once the
  leg has allocated its run directory, it writes `mcp-config.json` there, created new and readable
  by its owner alone (mode 0600). The copy holds the servers as read from the named file, before
  the run's own khive actor is attributed to them, so a resume attributes its own actor as the first
  run did. It is not a second read of the named file.
- **The record points at the copy.** `mcp_config` names the copy, and `mcp_config_origin` stays
  `explicit`. A new field, `mcp_config_named`, holds the absolute path the caller named. A resume
  reads `mcp_config` as before and never reads `mcp_config_named`, which is provenance only. A
  record whose `mcp_config_named` is not an absolute path, or whose origin is not `explicit`,
  refuses the resume before any config is read.
- **The copy is still a named set.** A resume hands it over as the whole set, as the first run had
  it: Claude gets `--strict-mcp-config`, and codex is given only those servers.
- **A resume copies it again.** A resume that replays a copy writes the set again into its own
  run directory and points `mcp_config` there, keeping `mcp_config_named`. Nothing in lionagi
  removes a run directory; a sweep outside it may, so the set lasts as long as the branch's newest
  run directory rather than its first. An automatic resume after a timeout replays the copy the
  same way rather than reading the named file again.
- **A copy that is gone refuses the resume.** The refusal names the file and the flags to go on
  with (`--mcp-config`, `--no-mcp-config`), as a recorded file that can no longer be read does
  today.
- **The record is written after the run directory exists.** The branch is persisted only after
  that point, so no branch can carry a record that points at a copy that was never written. A launch
  refused before its run directory exists (a profile's `scratch` or `deny_read` that the route
  cannot hold) leaves neither a copy nor a branch, as before. A branch with no record at all reads
  as before, and this amendment adds no way to reach that state.
- **Where the copy sits.** At `<lionagi home>/runs/<run id>/mcp-config.json`. No default write
  root holds the lionagi home, and the copy is among the run files a Claude Code child's file tools
  are denied by name (beside `run.json`, `checkpoint.json`, `branches` and `stream`). A Claude Code
  child's Bash is held to its working directory and `allowWrite`, and its file tools to the same
  roots by a hook; a codex child writes under its working directory, its granted roots and its
  scratch directory; an API model's write set under its working directory, the temporary directory,
  the uv cache and its granted roots. None of these reaches the copy unless the working directory or a granted
  root contains the lionagi home.
- **Records written before this amendment.** A record with origin `explicit` and no
  `mcp_config_named` keeps today's behaviour and reads the named file again.
- **`li o flow`.** Its checkpoint records a named config the same way (`mcp_config` and
  `mcp_config_origin: explicit`), and its resume reads the file again. The flow copies the set into
  its own run directory under the same rules, and its checkpoint gains `mcp_config_named`.
- **`agent.submit` takes no copy of a named config itself.** ADR-0048 Amendment 1's sentence on
  this stays true of the submit layer, and the job record's `mcp_config` still names the caller's
  file.

Limits:

- A set found by searching the launch directory is searched again on every resume, by design. It
  is not pinned, and a config placed in that directory or above it after the first run reaches the
  resume.
- A branch recorded before this amendment has no copy. Its resumes read the named file as it is
  then, until the branch is started fresh. A resume that names an MCP flag uses that flag for that
  leg only and does not rewrite the record.
- A leg with no filesystem boundary can rewrite the copy, as it can the run's other files: a child
  whose sandbox is switched off, a codex child with `bypass_approvals`, and a Gemini CLI child,
  whose sandbox grants no write set this launcher can verify.
- The copy holds each server's `env` and headers as the named file did. They now also sit in the
  run directory, as a discovered config's copy already does in the job directory.
- A resume that names `--mcp-config` reads that file as it is then. The copy governs only a resume
  that names no MCP flag.
- A copy that cannot be written fails the launch after its run directory exists. No branch is
  persisted, and the run's `run.json` keeps the `running` entry it was allocated with, as for any
  other failure between allocating the run and starting the leg.

**Amendment (2026-12-12) — measuring private khive copies.**

**Status: Accepted (2026-12-12).**

A server can restart after the writer exits, so it keeps its private copy. On first successful use
of a `khive-configs` directory, count regular files named by 64 lowercase hexadecimal digits and
`.toml`, without following links or reading contents. At 4,096 or more, `lionhub.agent.khive_actor`
logs one warning with the observed count and threshold. Below that, check again once this process
publishes enough copies to reach the threshold. Switching directories starts a fresh count. Other
processes may add files between counts. Counting failures leave launches unchanged. This
observation neither removes files nor limits writes. The job and resume copies are separate.

## Amendment 7 (2026-11-23) — an agent profile adds paths its child may not read

**Status: Proposed.**

The ask, in the words of the feature request ("Agent profiles: confine a leg's reads to its
working directory"): "`workload: heavy` keeps a Codex leg read-only and `light` gives
workspace-write with no network, but in both, reads reach anything the user can read." What it
wants: "A profile field (for example `read_roots: [cwd]` or `deny_read: [...]`) passed to each
provider's sandbox where it can be enforced, and a refusal at submit where it cannot, as `light`
already refuses for providers without a sandbox." This amendment answers the `deny_read` half.
An allow-list such as `read_roots` needs reads denied by default, which no route here has been
measured to do; it comes as its own amendment once that is measured, and the key is not added
before then.

Decision:

- **The profile key.** `deny_read: [path, ...]` in an agent profile's frontmatter. Each entry is
  an absolute path or starts with `~/`. A relative path, an entry with a `.` or `..` part, an
  entry holding a pattern character (`* ? [ ] { }`), and a value that is not a list of non-empty
  strings refuse the profile when it is loaded, and the message names the entry. Patterns are
  refused on every route, including those that could match one, so an entry always means the one
  path it names.
- **Links.** An entry whose existing part passes through a symbolic link to another path is
  refused, and the message prints the path it resolves to so the author can write that instead.
  On macOS `/tmp`, `/var` and `/etc` are links into `/private`, so an entry under them is refused
  this way. An entry that does not exist is accepted and denies the path if it appears. Doubled
  and trailing slashes are dropped, and an entry given twice is kept once.
- **Never read as absent.** A frontmatter the parser cannot read that names `deny_read`, and a
  `deny_read` key in a `---` block after the leading frontmatter, refuse the profile.
- **Tightening only, from any profile file.** The entries are added to the run's deny list after
  the `profiles.<name>.allow_read` exemptions are applied, so no exemption lifts one, and they are
  denied for editing too. They can stop a run and cannot widen one, so a profile file in a
  project's agents folder may carry them; exemptions stay limited to the profile files in the
  user's own agents folder, as before. What an exemption lifts is unchanged on every route.
- **The sandbox switch.** With the child sandbox switched off in `~/.lionagi/settings.yaml`, a
  run whose profile declares entries is refused, since nothing would hold them.
- **The probe record.** A codex launch with the `lionagi_child` permission profile needs a probe
  record for its binary. The record is keyed to the binary (resolved path, version and digest),
  not to the profile's content, and a profile's entries render through the same deny entries the
  probe measures, so they need no probe of their own.
- **Where it applies.** One row per launch surface and provider. A refusal names the reason shown
  here; a refusal "at launch" happens before the run directory exists.

| Launch surface | Provider | What holds the entries | Reason given when refused |
| --- | --- | --- | --- |
| `li agent`, and `agent.submit`, an agent schedule and a leg host's launch, which start `li agent` | Claude Code CLI, `heavy` or `light` | `sandbox.filesystem.denyRead` (Bash reads) and `Read` and `Edit` deny rules (the file tools) in the child's `--settings`; `light` removes the write tools and keeps the same sandbox | |
| the same | codex, `heavy` or `light` | deny entries of the `lionagi_child` permission profile. A working directory or write root that is, holds or lies inside an entry refuses the launch, as it does for every denied path | with `bypass_approvals`: codex's sandbox is off, so the entries would not hold |
| the same | Gemini CLI, on a host with `/usr/bin/sandbox-exec` | `DENY_READ_<n>` parameters of the macOS sandbox policy the CLI runs under | |
| the same | Gemini CLI, on a host without it | refused at launch | the CLI is held to the unreadable list only by the macOS sandbox, and this host has none |
| the same | an API model, `api_tools: write` | the macOS sandbox policy its commands run under | |
| the same | an API model, `api_tools: read` | refused at launch | its tools run in lionagi's process with no sandbox, so nothing denies a read |
| the same | any other CLI | refused at launch | the named provider has no child sandbox to hold them |
| `li o flow`, `li o fanout` and `li play`, the orchestrator's role | as the rows above for a CLI; an API model, whatever its tool set | as above; an API model is refused at launch | as above, at launch; an API model's tools are not built under a policy holding the entries |
| a worker's role in a flow, fan-out or play | as the rows above for a CLI; an API model, whatever its tool set | as above; an API model is refused | as above, when the worker is built, after the orchestrator's run directory exists; an API model's tools are not built under a policy holding the entries |
| an orchestration engine stage | any | refused when the stage's agent is built, before it counts against the engine's agent budget, when the role's profile declares `deny_read`, or fails to load and its file names `deny_read` or cannot be read | a stage takes only the model and effort from its role's profile, so nothing carries the entries to its child; a profile that does not load leaves the stage on its other settings |

Required checks:

- The key's accepted forms, each refused form naming its entry, a link refused with the resolved
  path printed, and an entry under `/tmp` refused naming where `/tmp` resolves where it is a link.
- A malformed, unreadable or misplaced `deny_read` refuses the profile; a project profile's
  entries are taken.
- Claude Code, the one route that reads exemptions: the rendered settings deny the entry while
  `allow_read` for the same profile names the same path, `heavy` and `light`, with a control
  showing that `allow_read` still lifts the path for a profile without the entry. Codex, the
  Gemini CLI and API models read no exemption: on each the rendered permission profile, macOS
  sandbox parameters or API-model policy contains the entry, with a control rendered without it.
- Each refusing route refuses with its reason. `li agent` refuses before the run directory exists
  for the Gemini CLI without the macOS sandbox and with the sandbox switched off, and so does an
  orchestrator whose model is the Gemini CLI without it. A worker whose model cannot hold the
  entries refuses when it is built, with a control showing the same worker builds when its role
  declares none. An engine stage refuses when its agent is built if its role declares entries,
  has a malformed `deny_read`, fails to load for another reason while its file names
  `deny_read`, or is a link whose target cannot be read; a stage whose role declares none
  builds, and so does one whose file fails to load the same way without naming `deny_read`. The sandbox switched off
  refuses the profile resolver, a Claude Code request, a codex request and a model build; codex
  refuses under `bypass_approvals`.
- On a macOS host where the sandbox can be applied, a command reads a control file and then a
  denied file in one run: the control read succeeds and the denied read fails.

Limits:

- Measured on codex 0.162.1 and 0.173.0 with the network on and without codex's network proxy, a
  unix socket under a denied path accepted a connection. A network-on profiled codex launch
  therefore runs under that proxy, which refuses every unix-socket connect its table does not
  list, and the table lists none (ADR-0133, "a network-on codex child runs under codex's network
  proxy" and "the network-on socket rule under the proxy"). What the proxy does is measured on
  codex 0.162.1 and 0.173.0 only: a binary that ignores the feature fails the network-on socket
  arm, one that rejects it fails the network-on run, and both are refused.
- An engine stage is refused rather than given a role's entries, as the table says. Carrying the
  entries to a stage's model is a later change with its own row here.
- A macOS sandbox deny rule was measured, on a case-insensitive volume, to refuse a read by a
  spelling in another letter case than the name on disk, beside a control read in the same run.
  How Claude Code matches its `Read` and `Edit` deny rules against a path spelled in another
  letter case is not measured.
- The entries are checked when the profile is loaded for a launch. A link made at an entry's path
  after that is not seen by the check; the sandbox then denies the spelling the entry names.

## Amendment 6 (2026-11-22) — a per-run writable scratch directory for an agent

**Status: Accepted (2026-11-23),** on a format-6 codex sandbox probe record from codex 0.162.1 in
which `scratch_env` passed (the child's `TMPDIR`, `TMP` and `TEMP` each named the directory and the
file written under `$TMPDIR` landed in it), with `read_only_write_root` and `write_entry` passed
beside it.

The ask, in the words of the feature request: "A reviewer profile's sandbox has no writable
temporary folder, so a reviewer agent cannot run the project's tests to check a claim." What it
wants: "A per-run scratch folder that is writable inside an otherwise read-only sandbox, declared
in the profile and removed or kept per run."

The directory is made whatever the role's workload or sandbox mode, a read-only one being only
the case the request names: a light codex child has `/tmp` and `$TMPDIR` read-only as well, so a
light reviewer has no temporary directory either.

Decision:

- **The profile key.** `scratch: true` or `scratch: keep` asks for one; `false` or no key asks
  for none. Any other value refuses the profile, so a request is never read as absent.
- **One directory per run.** An `li agent` run of such a role makes `<run state
  directory>/scratch`, mode 0700, once its run directory exists and before its first turn, and
  records `scratch: {path, keep}` in run.json. A name already there refuses the run. The path
  reaches the Claude Code or codex request as the endpoint's runtime state, never its config, and
  `scratch_dir` is one of `RUNTIME_STATE_NAMES`: no saved branch or stored config carries it into
  a later run, and a run without scratch clears one left on its endpoint.
- **The Claude Code child.** The path is the one write root the run adds to the child sandbox's
  policy, in `sandbox.filesystem.allowWrite` and in the roots of the file-tool hook, added after a
  stored policy is resolved again so the settings' own write list cannot drop it. It is also the
  child's `TMPDIR`, `TMP` and `TEMP`. A scratch path that is a symbolic link, or not a directory,
  refuses the launch; one that is gone adds nothing and warns.
- **The codex child.** Under the child sandbox a codex child runs under the `lionagi_child`
  permission profile (ADR-0133), and the resolved path is one write entry in that table in every
  workload and mode: beside the other write entries of a light or heavy table, and as the only
  write entry of a read-only one. The commands the child runs get `TMPDIR`, `TMP` and `TEMP` from
  three `-c shell_environment_policy.set.<NAME>=<path>` overrides, dotted keys so that a `set`
  table of the user's is merged and not replaced, placed after every caller override and the
  profile because codex keeps the last `-c` of a key. Codex's own process keeps its environment,
  so a light table's `:tmpdir = read` still names the directory codex started with, never the
  scratch directory. A link or a non-directory refuses the launch and a gone path adds nothing
  and warns, as for Claude Code. `scratch_dir` is runtime state of the codex request as well, in
  no dump, schema or stored config of it.
- **The codex gate.** A codex launch with a scratch directory needs the probe record's
  `scratch_env` arm, beside the arms its table already needs: a read-only table with the entry
  needs `read_only_write_root`, and a light or heavy one rests on `write_entry`. The probe's
  `scratch_env` run starts from a light table with one write entry and carries the three
  overrides. Its child prints `TMPDIR`, `TMP` and `TEMP` and writes one file under `"$TMPDIR"`.
  The arm passes when all three equal the directory and the file is in it, and otherwise fails
  with a note naming the values the child printed and whether the file landed in the directory.
  The record moves to format 6, and a record of format 5 or earlier admits no launch. A record
  whose `scratch_env` arm did not pass refuses a scratch launch with that arm named; the same
  launch without a scratch directory still starts on that record.
- **Codex refusals.** Each names its reason. Before the run directory exists: `bypass_approvals`,
  which turns codex's sandbox off, and the child sandbox switched off, which leaves no permission
  table to hold the entry. When the command is built, after the run directory and its scratch
  exist: a scratch path that is, holds or lies inside a denied location or the probe record
  directory; for a light table, or a heavy one under `exclude_slash_tmp` or
  `exclude_tmpdir_env_var`, a scratch path inside `/tmp` or `$TMPDIR`, as written or resolved,
  which that table makes read-only; and a record without a passed `scratch_env` arm. The run
  state directory is under the lionagi home by default, so the `/tmp` and `$TMPDIR` case does not
  arise in a default setup.
- **Removal.** In the run's shielded teardown, after the child's process group has ended, `true`
  removes the directory by its recorded path. It is refused, and left exactly as it is, when it is
  a symbolic link, is not a directory, is not named `scratch`, or is not directly in the run
  directory. A link inside is removed as a link and what it points to is left alone. When the
  first removal leaves something, a directory inside being read-only for one, every directory
  under scratch is opened with `O_DIRECTORY` and `O_NOFOLLOW` and given owner access through that
  descriptor, so no link is followed on Linux or macOS, and removal runs once more. What is
  inside a directory its owner cannot open for reading is left and named. Anything the
  removal raises is recorded as its error, and the teardown after it still runs. run.json's
  `scratch` then reads `removed` and `removal_error`; the error names what was refused or left.
  `keep` leaves the directory and reads `removed: false` with no error.
- **Sockets.** macOS limits a unix socket path to 104 bytes, and a tool that makes a socket under
  `TMPDIR` in a deep run directory can pass it. The docs say so; no shorter directory is made in
  its place.
- **Where it applies.** One row per launch surface and provider. A refusal names the reason
  shown here; a refusal "at launch" happens before the run directory exists.

| Launch surface | Provider | Scratch | Reason given when refused |
| --- | --- | --- | --- |
| `li agent`, and `agent.submit`, an agent schedule and a leg host's launch, which start `li agent` | Claude Code CLI | made, as above | |
| the same | codex | made: one write entry in the permission profile table, with `TMPDIR`, `TMP` and `TEMP` set for the child's commands through `shell_environment_policy.set`, on a record whose `scratch_env` arm passed; removed or kept by the removal above, unchanged, which already covers a directory the sandboxed child could write while the teardown runs outside the sandbox | under `bypass_approvals` or with the child sandbox off, refused at launch: no permission profile would hold the entry; a path over a denied location, the probe record directory, or a `/tmp` or `$TMPDIR` the table makes read-only, or a record without a passed `scratch_env` arm, refused when the command is built |
| the same | Gemini CLI | refused at launch | the Gemini CLI's sandbox does not bound reads and grants no single writable directory this launcher can verify |
| the same | an API model | refused at launch | an API-model run's tools run under lionagi's own seatbelt policy, which has no scratch root yet |
| the same | any other CLI | refused at launch | the named provider has no scratch directory support |
| `li o flow`, `li o fanout` and `li play`, the orchestrator's role | any | refused at launch | a flow, fan-out or play does not give its orchestrator or workers a scratch directory yet |
| a worker's role in a flow, fan-out or play | any | refused when the worker's role is resolved, after the orchestrator's run directory exists | the same |
| an orchestration engine stage | any | does not apply: a stage takes only the model and effort of a role's profile | |

Required checks:

- The key reads `true`, `keep`, `false` and no key, and refuses every other value it is tested
  with; the roster reports it only when set.
- A Claude Code run has the directory during its turn and records it; at run end `true` removed
  it and `keep` kept it, and run.json says which.
- A symbolic link inside scratch, to a file and to a directory outside, is removed and both
  targets survive. A symbolic link put in place of scratch is left, its target survives, and
  run.json carries the named error, both from the removal itself and from a run.
- A path that is a file, is named otherwise, or is outside the run directory is refused and left.
  A read-only directory inside is removed, a directory its owner cannot open is left and named,
  and opening up a directory changes nothing a link inside it points to. A removal that raises
  something other than an `OSError` is recorded in run.json, and the teardown after it still
  runs.
- The child's settings gain exactly the scratch path as a write root and in the hook's roots; a
  scratch path that is a link refuses the launch; a gone one adds nothing. The child's three
  temporary-directory variables name it, with an inherited and a given environment, and a run
  without scratch leaves the environment as it was. The path is in no dump of the request or the
  endpoint and reaches the rebuilt request.
- A Gemini CLI run is refused with its reason and no run directory; the reason for an API model
  is the one in the table. A codex run under `bypass_approvals`, and one with the child sandbox
  off, is refused with its reason and no run directory. An orchestrator role is refused with no
  run directory, and a worker role when it is resolved.
- A codex launch's table holds the resolved scratch path as a write entry, and nothing else
  changes, for a light, a heavy workspace-write, a heavy read-only and a heavy launch that names
  no mode; a launch without scratch carries no entry. Only the read-only tables need
  `read_only_write_root`, and only a scratch launch needs `scratch_env`.
- The three `shell_environment_policy.set` overrides name the resolved path, after a caller's
  override of the same key and after the profile; a launch without scratch carries none of them.
- Each codex refusal above, with a control: a scratch path beside a denied location is granted,
  and a heavy workspace-write table, which leaves `/tmp` writable, grants a path that a light one
  refuses. A link or a file as the scratch path is refused; a gone one adds nothing.
- The `scratch_env` verdict passes when the three variables equal the directory and the file is
  in it, fails when any one variable differs, and fails when the file lands elsewhere. A record
  of format 5 admits no launch.
- A scratch launch on a record whose `scratch_env` arm did not pass is refused naming the arm,
  and the same launch without scratch starts on that record; a passing record admits it.

Limits:

- The seatbelt policy that API models and the Gemini CLI run under gets the scratch root in a
  later change to this same amendment, with Amendment 5's file-link rules covering the new root
  and a probe arm proving that a hard link from scratch to a file outside the roots is refused.
  Until then it is refused as the table says.
- The handling of a hard link from the scratch directory to a file outside the writable roots has
  not been measured, by Claude Code's own sandbox or by codex's, as it has not been for the
  working directory.
- `scratch_env` is measured on a light table. A heavy or read-only launch rests on it for the
  variables and on `write_entry` or `read_only_write_root` for the write.
- An automatic resume runs in a run directory of its own and makes its own scratch; the first
  run's directory goes at that run's end unless kept.
- A process the child left running after the run can still write into the directory while it is
  removed. Removal reports what it could not remove, and nothing retries it.
- Before Python 3.13, removal descends recursively and holds a descriptor per level, so a tree
  deeper than the open-file limit (256 by default on macOS) is left and named.
- A directory its owner cannot open for reading, mode 0300 for one, is not opened up, so what is
  inside it is left and named.
- A kept directory stays until its run directory is removed; nothing sweeps kept directories.

## Amendment 5 (2026-11-21) — a hard link out of the roots is refused by name, measured per volume

**Status: Accepted.**

This amendment replaces the sentence of Amendment 2's Limits that reads "Making a hard link to a
file outside the roots, or to a file in `.git`, is refused." It was measured on the internal disk
only. On a volume mounted with ownership ignored (`noowners`, the default for an external APFS
disk), the policy as Amendments 2 and 4 build it lets a confined command make both links: `ln` of
a file outside the roots, and of the working directory's `.git/config`, into the working directory
succeeds there, while a plain write, a write into `.git`, and a move into or out of the roots are
still refused, and so is a link of a workspace file to a name outside the roots. Seatbelt does
not judge the source of `link(2)` by the write rules on that volume.
It does judge the file-link operation itself: `(deny file-link)` alone refuses every link there.

Decision:

- **File-link rules.** As its last rules, after the network and terminal rules, so no later rule
  can allow what they deny, the policy renders
  `(deny file-link (require-not (require-any (subpath WRITABLE_ROOT_i) ...)))` and one
  `(deny file-link (subpath ...))` for each read-only path and each unreadable entry. A policy
  with no writable root renders `(deny file-link)`. Every policy built by `SeatbeltPolicy` carries
  them: the write set and the gemini-cli policy alike. A link inside a root to a file inside a root
  still works.
- **A probe per volume.** `python -m lionhub.tools.seatbelt_link_probe --scratch <dir>` makes, in
  a fresh directory under `<dir>`, a workspace with a `.git/config`, a file outside the workspace
  and a symlink to that file inside it, builds the write set's policy for that workspace, and runs
  five arms: a link to the outside file must be refused, a link to `.git/config` must be refused,
  a link through the symlink (which `ln` follows, and which a confined command can make) must be
  refused, a link of a workspace file to a name beside the outside file must be refused, and a
  link to a file in the workspace must work. A refusal arm passes only on a non-zero exit with
  the `Operation not permitted` text, no name made where the link was asked for, and the file it
  would name at the link count it had before. The scratch directory is refused inside `/tmp`,
  `/var/tmp`, the platform temp directory or `$TMPDIR`, which the policy makes writable. Without
  `--scratch` it uses `<lionagi home>/state/seatbelt-link-probe`.
- **The record.** The probe writes `LIONAGI_HOME/seatbelt-link-probes/volume-<UUID>.json`,
  keyed by the volume UUID `diskutil info` reports for the mount point `df -P` names. It carries
  the kernel (`uname` system, release and version), a digest of the measured policy and each
  arm's outcome and evidence. The digest is the SHA-256 of the policy's text with every option
  that renders rules turned on: its own number of writable roots and read-only paths, the
  network and terminal rules, and one unreadable entry. The paths are parameters and stay out of
  it, so it covers every rule a launch can render and the policy's shape, not where it points.
- **The launch check.** A write-capable API launch (`api_tools: write`) is refused before the
  run exists unless, for the volume of every writable root of its policy, a record exists that
  is of the current format, names that volume, was made under the running kernel, carries the
  digest of the launch's own policy, and holds every arm as passed. A change to the rules, or to
  the roots and read-only paths the write set is built with, therefore asks for a new probe. A
  volume with no UUID, or whose UUID `diskutil` cannot report, cannot be keyed and is refused.
  A writable root that holds the record directory or lies inside it is refused, since a
  confined command could write a record there. The refusal names the volume and the probe
  command.

Required checks:

- The policy text carries the file-link rules as its last rules, one per read-only path and
  unreadable entry, and `(deny file-link)` with no root.
- On the host volume the probe passes all five arms and its record lets a launch through; with a
  policy that grants every write, the four refusal arms fail and the control passes.
- With every option that renders rules turned on, nothing after the first file-link deny allows
  anything, and a change to the terminal rules changes the digest.
- A launch is refused with no record, with a record whose arm failed or is missing (each arm), a
  record made for another kernel, policy text, volume or format, a record for a policy without
  the read-only path, an unreadable record, and a writable root above, equal to or inside the
  record directory. With records for two volumes, a launch is refused until both pass.
- The write-set launch asks the check with its own policy, and the read set does not.

Limits:

- The probe measures one volume at a time, by its UUID. A volume that is reformatted or replaced
  gets a new UUID and needs a new probe; a volume whose mount options change without a new UUID
  keeps its record.
- The probe and the check cover the write set. The gemini-cli policy gets the file-link rules but
  no launch check: no code refuses a gemini-cli process on a volume without a passing record.
  Gemini legs with tools stay held on this host until the gemini-cli launch calls the same check.
- A hard link that already exists inside a root before the leg starts is still written through to
  the file it shares, as Amendment 2 says.
- The record directory is outside every writable root of a checked launch. Another process of the
  same account can still write it.

## Amendment 4 (2026-11-20) — credential locations unreadable, a uv cache per leg, no keychain service

**Status: Accepted.**

For the write set, this amendment replaces these sentences of Amendment 2:

- in its Decision, "The policy denies by default, leaves reads unrestricted, and allows writes only
  under three roots: the leg's working directory, the uv cache (the directory `uv cache dir`
  reports, or uv's default location when `uv` is not on the path) and the temporary directory";
- in its Limits, the bullet that begins "Reads are not confined": reads now stop at the unreadable
  list, and the rest of that bullet holds for every other read;
- in its Limits, "A command that writes outside the three roots fails";
- in its Limits, "The uv cache is a writable root, and `uv` runs outside the sandbox install from
  it, so a command can change what a later unconfined `uv` run installs."

The write set's policy now denies by default and leaves reads open except for the unreadable list
below. It allows writes under two roots, the leg's working directory and the temporary directory,
which holds the leg's own uv cache. The working directory's `.git` stays read-only. A command that
writes outside the two roots fails. The rest of Amendment 2 stands.

This amendment also records the policy lionagi builds around the gemini-cli (Antigravity)
process, which no earlier decision describes. It uses the same policy type.

Decision:

- **Unreadable paths.** `SeatbeltPolicy` takes an opt-in `deny_read` list. Each entry is rendered
  as `(deny file-read* file-write* (subpath ...))` after the base read allow and the writable
  roots, so a denied path can be neither read nor overwritten, moved or added to. Each entry is
  denied in four forms: as written, where it sits once its parent directories resolve, at every
  link it passes through, and at the path it resolves to. A form that lies under `/dev` is left
  out, since denying `/dev/null` breaks every command that reads it. The other forms stay denied,
  so an entry that is a link to `/dev/null` is itself still denied. As with the roots, the paths
  reach the policy as parameters, never inside its text. Under a network-on policy each entry also
  gets `(deny network-outbound (subpath ...))` after the network rules, so a unix socket inside an
  entry cannot be connected to. The file rules do not cover it: a `connect()` is judged by the
  network rules, and without this rule a daemon listening inside a denied directory (a store's
  server socket, an agent socket) answers a confined command and reads or writes for it.
- **Where the list comes from.** One function in the child sandbox module,
  `credential_deny_read`, builds the list. The Claude Code policy starts from it, and the write
  set and the gemini-cli policy each pass it whole through `configured_deny_read`, which adds the
  `deny_read` entries of the global `child_sandbox` block and its `extends` files with no
  profile's `allow_read` exemption, so no policy can drop an entry another one denies and a path
  the user adds there reaches all three. It holds `DEFAULT_DENY_READ` (generic credential locations, local stores and shell
  histories), lionagi's own `.env` under `LIONAGI_HOME`, and every sign-in the subscription
  accounts directory keeps or names: the directory itself, the token files in it, the `.env` files
  its rows read and the homes of its Codex rows, each named as written and at the path it resolves
  to. It also holds the private directory of the Studio daemon's same-user reconnect socket,
  beside the daemon's store, because a connection there is answered with a pairing code and the
  daemon's key for that start. When the directory setting, the accounts file or one of its rows cannot be read, those
  sign-ins cannot be named, so the launch is refused with a configuration error rather than run
  with them readable. On the write set and the gemini-cli policy the refusal names no opt-out:
  turning the Claude Code child sandbox off does not lift it there. The
  gemini-cli policy keeps no entry of the list readable for its own sign-in, which it reads from
  its own state directory.
- **Overlap is refused.** A policy is refused when an unreadable entry is a writable root or holds
  one, since the leg could not use its own tree. It is also refused when an entry lies inside a
  writable root. The one exception is the temporary directory when it is not the workspace.
  Containment is judged by file identity where the paths exist, so an entry spelled in another
  case on a case-insensitive volume is judged the same way.
- **A uv cache per leg.** With `per_leg_uv_cache`, the shared uv cache is not a writable root.
  The policy makes a new, empty cache under the temporary directory, hands it to the confined
  commands as `UV_CACHE_DIR`, and removes it when the process exits. The write set and the
  gemini-cli policy both turn it on. The write set no longer runs the `uv cache dir` probe.
- **No keychain service.** The network rules no longer allow the lookup of
  `com.apple.SecurityServer`, so no confined command reaches it, network or not. With the lookup
  allowed, a confined command can ask `/usr/bin/security` for any item whose access list admits
  that tool, and the item is returned even when the keychain file's own directory is unreadable,
  because the service reads the file and the command does not. The gemini-cli completes a turn
  without the lookup: measured with Antigravity CLI 1.5.13 under the policy this amendment builds,
  with `~/.gemini/oauth_creds.json` denied and the keychain service out of reach, one turn
  returned `SUCCESS` (conversation `c017023a-3268-4c91-be14-3098a01e9160`), so the CLI signs in
  from its own state directory. ADR-0142, which is Proposed, excludes four credential services in its D2.
  This is one of them; this policy, which denies by default, has never allowed the other three
  (`com.apple.securityd`, `com.apple.securityd.xpc` and `com.apple.security.agent`).
  Antigravity CLI 1.5.19 keeps its sign-in in the login keychain and reads it through
  `/usr/bin/security`, so under this policy every turn fails to sign in. `child_sandbox.agy_keychain`
  in the global settings, off by default and refused in an `extends` file or a `profiles` entry,
  gives the gemini-cli policy alone the lookup again, and leaves `~/Library/Keychains` readable to
  it where a `deny_read` entry of the settings names that folder or a file in it:
  `/usr/bin/security` reads the folder's metadata before it asks the service, so with the folder
  denied the lookup alone does not sign the CLI in (measured with Antigravity CLI 1.5.20). An agent
  profile's `deny_read` entry for the folder still holds. No other policy takes either.
  Amendment 19 replaces this exception: the setting does nothing, and no policy opens the service.
- **The gemini-cli policy.** On a host with the sandbox, lionagi runs the whole CLI process under
  a policy built by `SeatbeltPolicy.for_workspace`, and leaves the CLI's own `--sandbox` flag out,
  since macOS refuses a second sandbox inside the first. Writes go under the working directory,
  the temporary directory and the CLI's state directory, and the working directory's `.git` stays
  read-only. The network is always on, since the CLI talks to its service. The process may
  allocate pseudo-terminals of its own for its shell tool. The CLI starts through `/usr/bin/env`
  with the per-leg `UV_CACHE_DIR`, so every command it runs inherits that cache. A CLI path that
  contains `=` is refused, since `env` would read it as a variable. On a host without the sandbox,
  a `yolo` request is refused and any other request runs with the CLI's own flags.

Required checks:

- The policy text and argv carry the read denials only when asked for, and never the paths.
- A denied file cannot be read under `sandbox-exec` directly, through a symlink, by listing its
  directory, by a hard link, by a copy, or under a path spelled in another case. A file in the
  workspace still reads.
- Each overlap refusal above is exercised. A denied path linked to `/dev/null` leaves `/dev/null`
  readable.
- A confined command sees the per-leg `UV_CACHE_DIR`, can write it, and cannot write the shared
  cache.
- Under a network-on policy, an item in a keychain the test creates under the temporary directory
  is not returned to a confined command and is returned outside it. The user's login keychain is
  never used.
- Under a network-on policy, a confined command cannot connect to a unix socket listening inside
  a denied directory, directly or through a symlink it plants in the workspace. Three controls run beside it: a file in that directory cannot be read, the
  same connect is refused with the network off, and a listener outside the list answers with the
  network on.
- On the write set and on the gemini-cli policy, a confined command cannot connect to a listener
  at the Studio daemon's reconnect socket path under a temporary LionAGI home, while a listener
  outside the list answers.
- The gemini-cli argv denies every entry of the list and sets a new, empty `UV_CACHE_DIR` on each
  launch. The shared uv cache is not one of its roots. A `yolo` request on a host without the
  sandbox, and a CLI path containing `=`, are refused.

Limits:

- Every read outside the list stays open, and with `api_network: true` it can still leave the
  machine. The list names known locations. A credential kept elsewhere is readable.
- On the gemini-cli policy the network is never off, so every read outside the list can leave the
  machine on every leg. That includes the CLI's own state directory, `~/.gemini/antigravity-cli`,
  where it keeps its refreshed login: the CLI must read and write it, and the commands its shell
  tool runs share its sandbox, so they can read that login too.
- The editor, reader and search tools run in this process, outside the policy. They keep their own
  path checks, not the unreadable list: a final symlink is refused, the resolved path must lie in
  the workspace, and protected names (`.env`, `.netrc` and private-key file names) are refused.
  That is why an unreadable path inside the workspace is refused rather than denied.
- Under the temporary directory, an unreadable path stays unreadable to commands. A command could
  still move a directory above it and read it under the new name. The exception exists because the
  temporary directory is shared scratch, and test harnesses keep a home there.
- A confined `uv run` works only where the environment already exists, since it installs nothing
  it would have to download or take from the shared cache. lionagi does not sync a leg's
  environment; whoever launches the leg syncs it before the leg starts.
- Other services in the network rules (trust evaluation, name resolution, configuration) stay
  allowed.
- With the network on, a unix socket outside the list stays reachable: an ssh agent, a container
  daemon, or any other local service listening outside the denied entries answers a confined
  command. The Studio daemon's reconnect socket is not one of them, since its directory is on the
  list. That holds for the write set and the gemini-cli policy. A Claude Code child gets the same
  directory on its deny list, but its sandbox has its own unix-socket rule, which this amendment
  does not change or measure. A Codex child's permission profile denies the directory as well,
  since it takes every `deny_read` entry of the policy; whether a connect there is refused is what
  ADR-0133's socket arms measure for each network state, and with the network on codex's network
  proxy refuses every unix-socket connect (ADR-0133, "a network-on codex child runs under codex's
  network proxy" and "the network-on socket rule under the proxy"). The list names the socket's
  directory as the launching process resolves it: beside that process's own store file, or in its
  LionAGI home when its store is not a file. A daemon started with another store path or home
  keeps its socket outside the list of a leg launched by a process configured differently.

## Amendment 3 (2026-10-27) — child environments for coding tools

**Status: Accepted.**

Coding-tool subprocesses do not automatically inherit declared credential environment variables.
Names come from secret settings fields, provider and account references, configured secret lookup
names, explicit authentication-variable declarations, and any name matching the sensitive-name
patterns already applied to MCP server environments. Matching for removal is case-insensitive.
An operator may grant exact named variables through the agent specification or coding toolkit;
tool-call arguments cannot grant them. Shell startup variables `BASH_ENV` and `ENV` are excluded
by default. The same environment policy applies with and without the Seatbelt command wrapper.
Configured worktree test gates and auto-repair commands run with the scrubbed environment because
they execute agent-edited code. Configured hooks, notifications, scheduled commands, secret
resolvers and provider processes retain their existing environment policies, including existing
MCP filtering.

The environment policy has two deny checks:

- `credential_env_names(...)` computes the declared name set from the `SecretStr` fields of
  `AppSettings`, provider `api_key_env` names, account `key_env` names, configured secret lookup
  names, and explicit authentication-variable declarations, including MCP authentication references.
  It reads names only, not credentials, and does not execute a secret lookup to discover them.
  Unset declarations remain in the set. When the global settings file cannot be read or its
  secret lookup section is invalid, the set is unknown: building a coding agent or toolkit raises
  `ConfigurationError`, and so does a command that computes the set itself (a standalone coding
  tool). The policy never falls back to a partial set.
- A variable is also removed when its upper-cased name contains any member of the existing
  `_SENSITIVE_ENV_PATTERNS` frozenset in `service/connections/mcp_wrapper.py`. The policy reuses that
  one pattern set; it does not copy it into a second catalog. This covers names such as
  `AWS_SECRET_ACCESS_KEY`, `DB_PASSWORD` and `SOMEVENDOR_API_KEY` without requiring a provider or
  account declaration.

The scrubbed environment is the default for bash and search, the Seatbelt writer and its cache
location discovery, automatic formatting, static tools, coding-tool Git helpers, and configured worktree test
gates and auto-repair commands. An explicitly supplied exec-cell environment remains an explicit
grant; prompt cells continue to refuse a nonempty supplied environment. An exec-cell environment
is supplied only by the Python caller that constructs the `Cell`; no tool call or agent-visible
argument can set it.

The operator-owned opt-in is `AgentSpec.command_env_allowlist: tuple[str, ...] = ()`, with the
matching `CodingToolkit(command_env_allowlist=...)` option and the same named opt-in on
`CodingEngine`. The specification's composition and YAML read/write paths preserve the names.
Names are literal variable names, not patterns or values. An opt-in restores the exact spelling
requested from the parent environment, including a name removed by either deny check; it does
not restore a different case alias or another credential variable. A missing variable adds
nothing. `LIONAGI_STATE_DB_URL` stays excluded from coding-tool environments even when named in
the opt-in. No bash or search tool-call argument can change the grant. Process-group ownership,
timeouts and output bounds keep their existing behavior.

Required checks use isolated settings and synthetic values:

- `bash env` exposes no denied name, including case aliases, with and without confinement.
- An unrelated non-credential variable survives. A pattern-only name is removed; a near miss such
  as `MY_TOKENIZER_PATH` survives when no pattern matches it.
- The opt-in restores exactly the named variable, including a pattern-only name, while other
  denied names and the state-store URL remain absent.
- Shell startup files named by inherited `BASH_ENV` or `ENV` are not loaded automatically by the
  default environment policy.
- Configured hooks still receive their intended credential variables under their existing policy.
- Configured worktree gates and auto-repair commands cannot read an ambient credential through
  agent-edited code by default; the named operator opt-in permits it when explicitly granted.

Limits:

This closes automatic credential-variable inheritance by coding tools. It does not confine reads:
a command can still read files the user can read, including `.env`, credential stores, and startup
scripts. A child can load those files or obtain credentials through other configured services.
Names in no declaration that match no pattern, and variables an operator explicitly grants, are
outside this protection. It is not a credential confidentiality boundary for arbitrary code.

## Amendment 2 (2026-10-25) — the write set runs its editor and bash under the macOS sandbox

Amendment 1 offered an API model the read tools only, and left the tools that write files or run
commands to a later decision that runs them inside an operating-system sandbox. This is that
decision, for macOS. It replaces Amendment 1's statement that `read` is the only tool set.

Decision:

- `api_tools: write` is a second tool set: the read set plus `editor` and `bash`. It runs only
  under macOS Seatbelt (`/usr/bin/sandbox-exec`). A profile, or a stored launch record, that names
  it on a host without an executable `/usr/bin/sandbox-exec` is refused before a run exists.
- Every bash command, and the write that ends every editor `write` or `edit`, runs in a child
  process under one policy. The policy denies by default, leaves reads unrestricted, and allows
  writes only under three roots: the leg's working directory, the uv cache (the directory
  `uv cache dir` reports, or uv's default location when `uv` is not on the path) and the
  temporary directory. The working directory's `.git` stays
  read-only, since a hook written there would later run outside the sandbox. Network is off
  unless the profile sets `api_network: true`, which is valid only with the write set. The policy
  takes the shape of the OpenAI Codex CLI's macOS sandbox.
- Seatbelt judges the resolved path, so each root is resolved before it is passed, and a write
  through a symlink that points outside the roots is refused wherever the link sits. The roots
  reach the policy as parameters, never inside its text.
- The editor still reads and checks paths in this process, and the child that writes opens the
  file without following a final symlink. `guard_paths` and `guard_destructive` stay registered as
  pre-hooks. They are the inner layer; the sandbox is the boundary.
- `AgentSpec` gains `seatbelt`, the policy the coding editor and bash run under, and
  `CodingToolkit` takes the same policy. `None`, the default for both, runs them in this process
  as before.
- The launch record gains `network`. A record written before it reads as off. A record that
  names the write set with a network value that is not a boolean, or the read set with network
  on, is refused like any other record this version does not run. A resume binds the recorded set
  again, under a policy built for the resume's working directory.

Limits:

- macOS only. On another host the write set is refused; confinement on Linux is a later decision.
- Reads are not confined. A command can read any file the user can and print it into the
  conversation, so the write set suits a workspace where that is acceptable. With
  `api_network: true` the same reads can leave the machine: a command can read any file the user
  can and send it to any host, so the network is for a workspace and a task where that is
  acceptable too.
- A command that writes outside the three roots fails: a commit in a worktree whose repository
  lives elsewhere, a `uv tool` install, a write under the home directory.
- The uv cache is a writable root, and `uv` runs outside the sandbox install from it, so a command
  can change what a later unconfined `uv` run installs. Files in the working directory that run
  later outside the sandbox (tests, build files, scripts) are writable because editing them is what
  the write set is for. The sandbox bounds where writes land, not what they contain, so read a
  leg's changes before running them. `.git` alone is read-only because git runs its hooks without
  anyone reading them.
- Seatbelt judges a write by the path the command names. Making a hard link to a file outside the
  roots, or to a file in `.git`, is refused. A hard link that already exists inside a root is
  written through to the file it shares, wherever else that file is named, so a working directory
  handed to a write-set leg is assumed to hold no hard links to files outside the roots.
- `sandbox-exec` is marked deprecated in its manual page. It is present and enforced on current
  macOS; a release that removes it turns the write set into a refusal, never into unconfined tools.

## Amendment 1 (2026-10-17) — an API-model `li agent` leg binds the read tools only

`li agent` refused every model that is not a CLI provider. A CLI provider runs its own tool loop,
so the whole leg is one `operate` call; an API model has no loop of its own, and one call would
be one model turn. The coding tools `create_agent` registers run inside this process with its
permissions. `guard_paths` and `guard_destructive` are pre-hooks on a tool call; they are not an
operating-system boundary, and nothing on this path stands where a CLI provider's own sandbox
stands.

Decision:

- `AgentSpec` gains `coding_tools: tuple[str, ...] | None = None`, the coding tools step 6 of D2
  binds when `tools` names `"coding"`. `None` binds the default set, as before.
  `context_management=False` still removes `context` from either set.
- `li agent` builds an API-model leg through `create_agent` only when its agent profile declares
  `api_tools: read`. The spec binds `coding_tools=("reader", "search", "context")`, the secure
  guards scoped to the leg's working directory, the profile's `role:` (default `reviewer`), and
  no MCP server. A profile's `khive_injection` keeps its recall on the leg with writeback off,
  whatever the profile sets, so no read output is stored in khive. The leg runs `Branch.ReAct(tools=True, max_extensions=N)`, with `N` from the
  profile's `max_extensions` (a whole number from 1 to 100, default 10), under the leg's
  `--timeout`.
- `read` is the only tool set. Any other `api_tools` value, `--preset coding` and `--image` are
  refused before a run exists, and a profile without the key is refused as before. Tools that
  write files or run commands are offered to an API model only by a later decision that runs
  them inside an operating-system sandbox.
- The branch records the tool set and bound under `metadata["api_launch"]` and is written to the
  run's branches directory after every turn. A resume runs the loop again from that record, with
  the read set bound again to the resume's working directory and the bound the resuming profile
  names; a resume under a profile without `api_tools`, or with `--image`, or of a record naming a
  tool set or a bound this version does not run, is refused before a run exists. A non-CLI
  branch without the record keeps the earlier path. Queued operator
  messages drain at turn end as further turns of the loop.
- A resumed Claude Code child keeps an agent profile's `allow_read` exemption only when the
  resume names that profile with `-a`: the profile named in the sandbox policy stored with the
  branch does not choose it, and a resume under another profile or none keeps the stored deny
  lists without the exemption.
- An API model is built from its model spec alone; the CLI display options (`-v`, `--theme`)
  are not put on its request, on a new leg or a resume.

`search` is held to what `reader` may read: it resolves its path inside the working directory,
passes the pattern to grep after `-e` so a pattern is never read as an option, and leaves out
the matches of every file whose path holds a name `reader` refuses (the basenames `.env`,
`.netrc`, `id_rsa`, `id_ed25519`, `id_ecdsa` and `.htpasswd`, in any case), which a recursive
search would otherwise reach. Other secret-bearing names, such as `.env.local` or a `.pem` file,
are not refused by either tool. Each match is read from the NUL grep writes after its file name,
so a name holding a newline is read whole, and binary files are skipped (`-I`), so no notice
names a matching file. A grep that runs past its 30-second bound fails the call; the rows it
read before then are not returned.

Limits: the loop's action protocol is lionagi's JSON action request, not a provider's native
tool calling.

## Context

LionAGI needs a reusable description of an agent without forcing description-time code to open
files, resolve credentials, construct an API provider, discover remote tools, or allocate a live
conversation. It also needs one place where that description becomes a fully wired `Branch`.
The shipped implementation divides those responsibilities between `AgentSpec` and
`create_agent()`.

This ADR answers six concrete problems.

**P1 — Identity and runtime state have different lifetimes.** A casts `Role` and ordered
`Mode` set can be inspected, validated, serialized in part, and reused without a provider.
A `Branch` owns live message, action, model, logging, capability, observer, memory, and context
state. Treating the declarative input as the live agent would make composition perform I/O and make
reuse dependent on construction order.

**P2 — Role-backed construction has cross-cutting wiring.** Provider selection, effort translation,
trusted settings, the Lion system preamble, built-in tools, MCP discovery, and emission grants must
agree. If every caller performs those steps independently, prompt order and granted capability
sets drift.

**P3 — prompt and emission overrides need three-state semantics.** The prompt has four ordered
sources. Emission selection distinguishes “use the Role declaration,” “replace it,” and “grant
nothing.” Collapsing `None` and an empty tuple would remove a useful denial state.

**P4 — raw prompt workers are legitimate but are not casts agents.** CLI orchestration supports
bare workers and external prompt profiles. They have no `Role` to compose and therefore cannot
implicitly acquire a Role emission contract. Their direct `Branch` construction is an explicit
escape hatch, not a second Role-backed factory.

**P5 — two unrelated facilities currently use “context” language.** The
`AgentSpec.context_management` flag controls the coding toolkit's `context` tool and a one-line
prompt hint. Pre-turn `ContextProvider` registration and execution live on `Branch` and chat/run
operation preparation. Setting the agent flag does not configure, disable, or populate the provider
registry.

**P6 — the current boundary leaks mutation and has incomplete export and interception coverage.**
Settings hooks and permission hooks are appended to the passed `AgentSpec` during construction.
Reusing one instance can therefore duplicate handlers. The YAML writer omits several serializable
fields. MCP tools are discovered after built-in tool interception and do not receive the resolved
permission preprocessor.

The as-built dependency direction is:

```text
casts Pattern/Role/Mode
          │
          ▼
   casts Profile
          │
          ▼
      AgentSpec                 Branch.providers
   (declared intent)        (pre-turn live registry)
          │                         ▲
          ▼                         │
     create_agent ───────────────► Branch
  settings/provider/tools/         live conversation
  prompt/MCP/capability grants
```

| Concern | Decision |
|---|---|
| Declarative agent contract | D1: `AgentSpec` owns Role-backed identity and requested runtime intent, not live state. |
| Materialization boundary | D2: `create_agent()` is the canonical Role-backed path for I/O, Branch allocation, tools, and grants. |
| Prompt and emission composition | D3: Prompt sources are ordered and emission selection keeps its three distinct states. |
| Raw-prompt construction | D4: Direct `Branch` construction is a visible non-casts escape hatch with no implicit Role grants. |
| Pre-turn context | D5: `ContextProviderRegistry` remains Branch/operations state; `context_management` is only a coding-tool switch. |
| Persistence and reuse | D6: The current YAML and construction mutation are recorded as shipped limitations, not treated as intended completeness. |

This ADR does not decide:

- How per-role model, effort, modes, and external-profile precedence should be resolved. That target
  belongs to ADR-0043.
- How prompt directives are renamed or executable permission interception becomes complete. That
  target belongs to ADR-0044.
- The internal ranking, budgeting, or writeback behavior of context providers. This ADR records
  only their ownership boundary because the full mechanism belongs with messages and operations.
- Provider endpoint selection and rate limiting beyond the inputs that the factory consumes.
- Session-level hook ownership. ADR-0047 records those scopes.
- Branch lifecycle after construction, including chat, operate, persistence, and orchestration
  scheduling.

## Decision

### D1 — `AgentSpec` is a declarative Role-backed runtime request

`AgentSpec` contains a casts `Profile` plus requested runtime choices. It is not a provider, tool
registry, capability registry, or conversation.

**The contract** (`lionagi/agent/spec.py`):

```python
@dataclass
class AgentSpec(HooksMixin):
    profile: Profile
    model: str | None = None
    effort: str | None = None
    tools: tuple[str, ...] = ()
    permissions: PermissionPolicy | None = None
    grant_emissions: bool = True
    emits: tuple | None = None
    pack: str | Pack | None = "default"
    lion_system: bool = True
    extra_prompt: str | None = None
    hook_handlers: dict[str, list[Callable]] = field(default_factory=dict)
    cwd: str | None = None
    yolo: bool = False
    mcp_servers: list[str] | None = None
    mcp_config_path: str | None = None
    context_management: bool = True
    coding_tools: tuple[str, ...] | None = None  # Amendment 1

    @classmethod
    def compose(
        cls,
        role: Any,
        *,
        modes: list[Any] | None = None,
        model: str | None = None,
        effort: str | None = None,
        tools: tuple[str, ...] | list[str] = (),
        permissions: Any = None,
        pack: str | Pack | None = "default",
        grant_emissions: bool = True,
        emits: tuple | None = None,
        system_prompt: str | None = None,
        cwd: str | None = None,
        yolo: bool = False,
    ) -> AgentSpec: ...
```

`compose()` creates `Profile.compose(role, modes=...)`, resolves the permission representation,
copies `tools` to a tuple, stores `system_prompt` as `extra_prompt`, and returns. It does not
load settings, inspect MCP files, instantiate `iModel`, or allocate `Branch`.

Permission inputs accepted at this boundary are:

| Input | Stored result |
|---|---|
| `None` | `None` |
| existing `PermissionPolicy` | same object |
| `dict` | `PermissionPolicy.from_dict(dict)` |
| `"safe"`, `"read_only"`, `"allow_all"`, `"deny_all"` | corresponding preset |
| unknown string | `ValueError` listing valid presets |
| any other type | `TypeError` |

Hook declaration is mutable builder syntax on the spec:

```python
spec.pre(tool_name, handler)       # key "pre:<tool_name>"
spec.post(tool_name, handler)      # key "post:<tool_name>"
spec.on_error(tool_name, handler)  # key "error:<tool_name>"
```

Each method appends in declaration order and returns the same spec for chaining.

**Exact semantics.**

- Empty `tools` means no agent-factory tools are registered. It does not mean “all tools.”
- `pack=None` disables the directives block. `pack="default"` loads the packaged pack and raises
  if that resource cannot be loaded. A non-default string is not a file path here; it resolves to
  no pack and therefore renders no directives. A caller must pass a `Pack` object for a custom
  pack.
- `system_prompt=""` is normalized to `None` by `compose()`.
- `mcp_servers` and `mcp_config_path` are model fields but are not accepted by `compose()`; callers
  set them on the returned spec or construct the dataclass directly.
- `AgentSpec.coding()` fixes Role `implementer`, effort default `"high"`, and tool request
  `("coding",)`. With `secure=True` it appends destructive-command and workspace path guards.
- The spec is mutable. “Declarative” describes its responsibility, not frozen value semantics.

**Why this way.** A value-like request separates inspectable identity from external effects while
remaining Python-native: Role and Mode objects, model classes, permission objects, and callables do
not need a second configuration language. A fully frozen spec was not shipped because hook builder
methods and coding preset adjustment currently mutate fields.

### D2 — `create_agent()` is the Role-backed materialization boundary

Role-backed callers use the asynchronous factory. It is the only shipped construction path that
both composes the casts prompt and grants the resulting Role emission contract.

**The contract** (`lionagi/agent/factory.py`):

```python
async def create_agent(
    config: AgentSpec,
    *,
    load_settings: bool = True,
    project_dir: str | None = None,
    trust_project_settings: bool = False,
    trusted_hook_modules: set[str] | frozenset[str] | None = None,
    chat_model: Any = None,
    log_config: Any = None,
) -> Branch: ...
```

The materialization sequence is normative as-built behavior:

```text
1. optionally load settings and append trusted hooks to the passed spec
2. accept chat_model, or parse spec.model and construct iModel
3. allocate Branch
4. compose and install the system message
5. append PermissionPolicy as "security_pre:*" on the passed spec
6. register requested built-in/coding tools (`coding_tools` selects the coding set, Amendment 1)
   and attach their hooks
7. discover and register MCP tools
8. grant the resolved emission Operable, when non-empty
9. return Branch
```

Provider construction translates `provider/model` strings through `parse_model_spec()`. Explicit
`chat_model` wins. Otherwise, if `spec.model` is absent, the factory supplies no model keyword and
`Branch` applies its own default. Provider-specific effort and yolo keyword maps are used only when
the provider supports them. CLI providers receive the placeholder API key their subprocess
transport expects; API providers must resolve real credentials.

Settings trust is two-dimensional:

- Global `~/.lionagi/settings.yaml` may load when `load_settings=True`.
- Project settings are included only when `trust_project_settings=True`.
- Python hook imports are restricted to `trusted_hook_modules`; the default set contains only
  `lionagi.agent.hooks`.
- An untrusted configured module raises `PermissionError` in every phase.

**Amendment 11 (2026-12-01), configured Python tool hooks. Status: Accepted.**
If a configured `pre` hook's target module or callable is missing, agent construction
raises a configuration error naming the configured hook and tool. A non-callable
attribute is an unresolved target. For `post` and `on_error`, an unresolved target
produces a warning and only that observer is skipped. In every phase, an exception
raised while a real hook module initializes, including a missing dependency, propagates.
An unrecognized hook entry shape raises a configuration error for `pre` and produces a
warning and skips the observer for `post` or `on_error`.

Settings hook input has this shipped shape (`lionagi/agent/settings.py`):

```yaml
hooks:
  pre|post|on_error:
    <tool-name>:
      - "trusted.module:function"
      - python: "trusted.module:function"
      - command: ["executable", "arg", "{argument_key}"]
```

A single mapping/string may be supplied instead of the per-tool list and is normalized to a
one-item list. Python import paths without `:` and trusted modules/functions that cannot be
imported resolve to no handler. A command must be an argv list of strings; shell strings raise
`ValueError`.

Pre-command hooks send the argument mapping as JSON on stdin, serialized before the subprocess
starts. A mapping that cannot be serialized, non-zero exit, subprocess creation failure, and the
10-second deadline raise `PermissionError`, preventing the Tool. Post-command hooks send the result
mapping and log/swallow serialization, subprocess or timeout failure; a result that cannot be
serialized starts no subprocess. On a timeout, a failed exchange with the subprocess, or
cancellation, both hooks terminate the process group, then wait up to 2 seconds for exit;
cancellation is re-raised after the wait, and a cancellation that arrives during the wait is
raised in place of the hook's own error. The group is terminated even when the hook process has
already exited while a process it started holds its pipes: members carrying the marker set at
spawn identify the group. A cancellation that arrives while the subprocess is being created
terminates its group once creation completes. Ten and two seconds are inherited
implementation values; no recorded rationale establishes those exact thresholds. An `on_error`
command currently builds the post-shaped callable and is appended to `error:<tool>`, but the
shipped Tool execution path never invokes error handlers (ADR-0044 records the target repair).

MCP discovery follows this search contract:

| Input | Behavior |
|---|---|
| existing `spec.mcp_config_path` | load only that path |
| non-existing explicit path | load nothing; do not fall back |
| no explicit path, project trust true | search ancestor `.lionagi/.mcp.json` and `.mcp.json` |
| no project match | try `~/.lionagi/.mcp.json` |
| no file | return without discovery |
| `mcp_servers is None` | discover all configured servers |
| explicit list | load only the named servers |

The factory calls `ActionManager.load_mcp_config()` with `mcp_security=MCPSecurityConfig.trusted()`
explicitly for every explicitly selected MCP path -- it does not rely on `load_mcp_config()`'s own
omitted-policy handling, which fails closed now that an omission is no longer upgraded to a
permissive policy (ADR-0011 delta row 3). `AgentSpec` does not expose an `mcp_security` field, so a
caller building through this path cannot request a narrower transport policy than `trusted()`. This
is current behavior, not the aspirational trust contract in ADR-0044.

**Error and repetition semantics.**

- A settings parse, explicit untrusted hook, provider-construction, Branch-construction, prompt,
  built-in tool registration, or emission-grant error propagates; the factory does not return a
  partial Branch.
- Per-server MCP discovery failures other than transport denial are logged by `ActionManager` and
  represented as an empty tool list for that server. Transport-policy denial propagates.
- There is no rollback of external work already performed before a later construction failure.
- Constructing twice from the same spec re-applies settings hooks and inserts another permission
  hook. The factory aliases `spec = config`; it does not copy.
- Built-in tool duplicate handling is delegated to `ActionManager.register_tool(update=False)` and
  raises for duplicate function names.
- MCP registration occurs after built-in interception. Newly discovered `Tool` objects keep their
  own default pre/postprocessor fields and do not receive the spec hook chain.

**Why this way.** The factory is the imperative shell around the declarative spec. It centralizes
cross-cutting order without moving provider or filesystem effects into casts. Keeping Branch
allocation here also gives emission grants one auditable construction point.

#### Proposed amendment to D2 — applying effort to a supplied model

A caller that prepared a model can tell `create_agent` whether it already applied the
spec's effort. Add the keyword-only argument `effort_in_model: bool | UnsetType = Unset`
alongside `chat_model`. It applies to this call alone. It leaves the spec's effort,
recorded origins and saved settings unchanged.

| Model at entry | Argument | Result |
| --- | --- | --- |
| `chat_model` supplied | `True` | Skip only effort application. The caller takes responsibility for the chat model and any separate parse model. |
| `chat_model` supplied | `False` | Apply the ordinary effort rules even if the spec records that effort was already applied. |
| `chat_model` supplied | Omitted | Honor the recorded `effort_in_model`. An absent record means false. |
| No supplied model | Omitted | Keep the construction rules for a named model and the Branch default. Ignore any record about a supplied model. |
| No supplied model | Either boolean | Raise `ValueError` naming `chat_model` and `effort_in_model`. |

Omission and the existing `Unset` sentinel mean the same thing. A model is supplied when
`chat_model is not None` on entry. Reject any other `effort_in_model` value, including `None` and
the integers 0 and 1, with `TypeError`. Check the argument before loading settings,
changing the spec or building a Branch.

Under the ordinary rules, empty effort adds nothing. Keep provider validation, precedence
and clamping. A change to a caller's model goes on a branch-local copy sharing its session
and executor. Preserve the original when there is no update. A shared chat and parse model
stays shared. Apply the same decision to an independent parse model. In every case keep
the profile's sandbox and read restrictions, account rules and server selection.

`li agent` passes `effort_in_model=True` for a model it prepared and continues to record
the effort's origin. When switching accounts, pass the same explicit choice through
`_prepare_supplied_agent_model` for each replacement the CLI prepares. A previous model's
preparation alone says nothing about its replacement.

**Compatibility.** Keep `AgentSpec.set_origins` and `setting_origins.effort_in_model`
as documented in [the agent config reference](../api/agent-config.md). A normal load
ignores origins. A trusted load accepts only a boolean for this key and defaults it to
false. Saving writes it only when true. Recording an effort origin without the boolean
clears it. Recording only the model origin preserves it. Direct assignment of effort,
even to its existing value, makes it explicit and clears the record. A copy preserves
the record unless it changes effort.

For at least one full minor release with the new argument available, callers can still
pass `_effort_in_supplied_model` to `AgentSpec`. It supplies the recorded choice, so
`create_agent` honors it on omission and either explicit boolean overrides it for that
call. Announce the deprecation in the API reference and release notes. Emit no runtime
warning in this cycle. The generated constructor also receives this field on ordinary
`dataclasses.replace` copies. For one prepared model, migrate to
`await create_agent(spec, chat_model=model, effort_in_model=True)`. To save the choice
with the spec, use `set_origins` with the effort's origin. After this cycle, removing
the private constructor input requires a separate compatibility decision and release
note. Keep one recorded choice with the origin. Never infer preparation from request fields.

**Acceptance.** Exercise every row, both overrides of the opposite recorded choice, both
load modes, invalid and missing keys, copies, direct assignment and the old constructor.
Check warning behavior on construction and copy. Count effort applications on the first
model and an account replacement. Verify effective chat and parse requests, the original
model and continued profile enforcement. Show that a rejected argument runs no settings
hook and that two calls sharing a spec can make different choices without changing its
effort origin.

### D3 — prompt order and emission selection are deterministic

**The prompt contract** (`lionagi/agent/spec.py` and `lionagi/agent/factory.py`):

```text
optional LION_SYSTEM_MESSAGE
Role.body
Mode[0].behaviors
Mode[1].behaviors
...
selected Pack RolePolicy block
extra_prompt
optional coding-context one-liner
```

Within `AgentSpec.build_system_message()`, non-empty parts are joined by exactly two newline
characters. The Role policy block renders sections in this order when their tuples are non-empty:
`## Authority`, `## Operational Boundaries`, `## Escalation Conditions`. The factory then
prepends `LION_SYSTEM_MESSAGE.strip() + "\n\n"` when `lion_system=True`. The coding-context
one-liner is appended before that preamble step when `"coding" in spec.tools` and
`context_management=True`.

An empty composed message installs no system message. An empty casts body can still produce a
message through directives, extra prompt, or the coding one-liner.

**The emission contract**:

```python
def emission_operable(self) -> Operable | None:
    if not self.grant_emissions:
        return None
    if self.emits is not None:
        return build_emission_operable(
            tuple(self.emits),
            name=f"{self.profile.role.name}_emissions",
        )
    return self.profile.emission_operable()
```

| State | Meaning |
|---|---|
| `grant_emissions=False` | grant nothing, regardless of `emits` |
| `grant_emissions=True, emits=None` | use the Role's declaration |
| `grant_emissions=True, emits=(...)` | replace the Role declaration |
| `grant_emissions=True, emits=()` | explicit empty override; grant nothing |

A non-empty emission tuple is converted to an `Operable` and gains
`EscalationRequest` unless already present. The factory calls
`branch.grant_capabilities(op)` only for a truthy non-`None` result.

**Why this way.** Ordered prompt composition makes mode ordering meaningful and reproducible.
Three-state emission selection lets orchestration suppress, inherit, or narrow a Role contract
without editing the Role itself.

### D4 — direct `Branch` construction is a raw-prompt escape hatch

CLI orchestration has two construction families (`lionhub/src/lionhub/serve/cli/orchestrate/_orchestration.py`):

```text
built-in casts Role
    AgentSpec.compose(role, modes, extra prompt)
    → create_agent(...)
    → Branch with casts prompt and factory wiring

bare worker or external AgentProfile replacement
    Branch(chat_model=..., system=verbatim_system, ...)
    → no Profile composition
    → no Role emission grant
```

A task-level `system_prompt_override` also selects the verbatim path. External profile prompt text
wins over casts composition in the current CLI. Bare workers receive the fixed bare-worker prompt.
Both branches can later be included in a `Session` and receive session-owned routing, but that does
not retroactively make them Role-backed agents.

**Exact semantics.**

- Direct construction is not prohibited; it is the supported path for identities with no casts
  Role.
- A raw path receives no pack directives, Role body, Mode behaviors, factory settings hooks, agent
  permission hooks, built-in agent tools, MCP discovery, or Role emission grants unless its caller
  wires those separately.
- `grant_spawn` is granted after either construction path by orchestration and is independent of
  Role emissions.
- The distinction is behavioral, not merely a different constructor spelling.

**Why this way.** Forcing verbatim prompts through a fabricated Role would claim typed emissions
and directives the prompt did not declare. Conversely, allowing Role-backed callers to bypass the
factory would duplicate and eventually drift the materialization stack.

### D5 — pre-turn context providers belong to `Branch` and operations

The coding context-tool switch and pre-turn provider registry are separate contracts.

**The provider ownership contract** (`lionagi/session/branch.py` and
`lionagi/protocols/context_providers.py`):

```python
class ContextProvider(Protocol):
    async def provide(
        self,
        branch: Branch,
        instruction: Instruction,
    ) -> str | None: ...

class ContextProviderRegistry:
    def __init__(self, budget: int = 2000): ...
    def register(
        self,
        provider: ContextProvider,
        *,
        priority: int = 0,
        max_tokens: int | None = None,
        name: str | None = None,
    ) -> None: ...

class Branch:
    @property
    def providers(self) -> ContextProviderRegistry: ...
```

`Branch.providers` lazily creates the registry. Chat and run preparation invoke it only when
entries exist and a system message provides a render target. Provider blocks are inserted into the
first-message system-guidance fold for that turn, never into the durable message record, and the
per-turn slot is cleared after request preparation. Provider failure is recorded and skipped.

The default 2,000-token provider budget is inherited from the implementation; no recorded rationale
explains that exact number. It bounds ephemeral injection, not the coding context tool.

By contrast, `AgentSpec.context_management=False` has exactly two factory effects:

1. remove `"context"` from `DEFAULT_CODING_TOOLS` before binding `CodingToolkit`;
2. omit the context-curation prompt one-liner.

It does not touch `Branch._context_providers`, `Branch.providers`, or operation preparation.

**Why this way.** Providers depend on the current Branch, instruction, progression, and per-turn
render slot. They are live operation state. The coding context tool is simply one requested tool
plus user guidance and belongs to agent construction.

### D6 — current YAML is a partial export and construction is not idempotent

The shipped YAML surface is:

```yaml
role: <canonical role name>
modes: [<canonical mode names>]
model: <string-or-null>
effort: <string-or-null>
tools: [<tool requests>]
pack: <string-or-null>
system_prompt: <literal-extra-prompt-or-null>
yolo: <bool>
lion_system: <bool>
context_management: <bool>
cwd: <optional string; omitted when falsy>
```

`from_yaml()` additionally accepts `permissions`, but `to_yaml()` never writes it. The writer also
omits `grant_emissions`, `emits`, `hook_handlers`, `mcp_servers`, and
`mcp_config_path`. A `Pack` object serializes as `pack: null`. Hook callables are intentionally
code-only; the remaining omissions make the method a partial export rather than a full spec
round trip.

The current code does preserve `lion_system=False` and `context_management=False` on read because
it restores those keys explicitly after `compose()` applies its defaults.

Construction mutates two parts of the input:

- `apply_hooks_from_settings()` appends resolved handlers through `HooksMixin`;
- `_apply_permissions()` inserts `policy.to_pre_hook()` into `security_pre:*`.

No marker deduplicates either operation.

**Why this way.** The first version optimized for a convenient, human-readable subset and builder
ergonomics. This ADR does not reclassify those choices as a stable persistence or idempotency
contract; the delta below makes the intended repair explicit.

## Consequences

- Callers can inspect and compose Role identity without allocating a provider or Branch.
- Role-backed construction has one place for prompt, tool, MCP, and emission ordering.
- Raw prompts remain possible without silently inheriting a typed Role contract.
- Maintainers debugging an unexpected prompt must check Profile, pack, extra prompt,
  `lion_system`, and the coding-context condition in that order.
- Maintainers debugging tool authorization must distinguish tools registered before and after MCP
  discovery; current coverage is intentionally recorded as incomplete.
- Reversing D1/D2 would be expensive because casts, CLI orchestration, Branch, provider creation,
  and capability grants would all need a new shared lifecycle owner.
- Reversing D4 is moderate cost but requires a typed external Role loader so raw identities can
  truthfully declare emissions.
- Reversing D5 would couple construction to per-turn Branch state and would blur two existing
  context facilities.
- Construction can leave partial external setup before failure and can accumulate handlers on a
  reused spec. Callers needing repeatable construction should create a fresh spec until the delta
  is closed.
- The factory's current transport trust default for an explicitly selected MCP file is broader than
  its project-file discovery default; ADR-0044 owns the target correction.

## Current-vs-ideal delta

| # | Delta | Size | Issue |
|---|---|---|---|
| 1 | Make settings and permission application non-mutating and idempotent; accept when constructing twice from one `AgentSpec` installs each handler exactly once and leaves the spec unchanged. | M | (filled at issue-open time) |
| 2 | Apply the resolved permission/interceptor chain after all tools, including MCP-discovered tools, are registered; accept when `deny_all` blocks an MCP tool call in a regression test. | M | (filled at issue-open time) |
| 3 | Define the `AgentSpec` YAML contract as either a complete serializable round trip or an explicitly named partial export; accept when permissions, emission settings, and MCP fields are preserved or documented as excluded. | M | (filled at issue-open time) |
| 4 | Separate the coding context-tool flag from Branch context-provider terminology; accept when public names and documentation cannot imply that `context_management` enables or disables `ContextProviderRegistry`. | S | (filled at issue-open time) |

## Alternatives considered

### Put provider construction and filesystem discovery inside `AgentSpec.compose()`

This would make one call appear self-contained and could return a ready-to-use object. It lost
because composition would become asynchronous and environment-dependent, Role/Profile tests would
need provider credentials and filesystem fixtures, and merely inspecting intent could allocate live
resources. The shipped pure-description/effectful-factory split keeps those failure domains apart.

### Require every caller to construct `Branch` directly

This would remove one factory abstraction and let specialized callers tune every detail. It lost
because each Role-backed caller would have to reproduce prompt ordering, provider effort mapping,
settings trust, tool attachment, MCP discovery, and emission grants. The existing CLI already shows
why direct construction is appropriate only when no Role contract exists.

### Make `AgentSpec` the live agent facade

The spec could hold a Branch internally and forward chat and tool methods. That would provide one
user-facing object, but it would combine reusable configuration with one mutable conversation
identity. Copy, serialization, restart, and multi-Branch use would become ambiguous, so the shipped
types keep the lifecycle boundary explicit.

### Treat external prompts as synthetic Roles

This would route every worker through the factory and reduce constructor variety. It lost because a
prompt file does not provide typed emissions, artifact defaults, canonical Role identity, or a
validated Mode contract. Fabricating those fields would grant ambient capabilities. ADR-0043
instead requires explicit overlay or replacement disposition.

### Make `context_management` control both coding tools and providers

One switch would be superficially convenient. It lost because providers are registered on a live
Branch and may be useful to chat-only agents with no coding toolkit. Conversely, the coding context
tool may be disabled without disabling externally registered pre-turn knowledge.

### Collapse `emits=None` and `emits=()`

A two-state API would be simpler. It lost because orchestration needs both inheritance from the Role
and an explicit “grant nothing” override. `grant_emissions=False` remains the stronger global
short-circuit.

### Make YAML a pickle-equivalent full snapshot

A complete snapshot could preserve callables and runtime objects. It lost because hook callables,
provider clients, and `Pack` objects are code/runtime state and unsafe or non-portable to deserialize
as data. A complete data contract can include serializable intent while keeping code-only handlers
explicitly excluded.

## Notes

In pari materia resolves the boundary: `AgentSpec` fields are interpreted alongside their actual
factory and operation consumers, not as a claim that every similarly named runtime facility is
agent configuration.

Source anchors: `lionhub/src/lionhub/agent/spec.py`, `lionhub/src/lionhub/agent/factory.py`,
`lionhub/src/lionhub/agent/settings.py`, `lionagi/protocols/action/manager.py`,
`lionagi/session/branch.py`, `lionagi/protocols/context_providers.py`,
`lionagi/operations/chat/_prepare.py`, and
`lionhub/src/lionhub/serve/cli/orchestrate/_orchestration.py`.
