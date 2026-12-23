# Subscription accounts for CLI agents

`lionhub.agent.subscription_accounts` lets one machine run CLI legs on several subscription
logins at once. A Claude Code account is a login token. A Codex account is a Codex home
directory, with its own `auth.json` and `config.toml`.

## The requirement

The feature asks for:

1. A custom Codex home that an agent definition can set.
2. Multi-account management, where a Claude Code account is a token and a Codex account is a home.
3. Reading a token from the macOS keychain.
4. Reading a token from a `.env` file.

Every decision below that goes beyond those four points is marked **(design choice)**.

## Where accounts are listed

All accounts live in one directory, `LIONAGI_LOGINS_DIR`, which defaults to `<LIONAGI_HOME>/logins`.

- The setting is read from the process environment first, then from `<LIONAGI_HOME>/.env`.
- **(design choice)** A working directory's own `.env` is not read for this setting, so a checkout under review cannot point a leg at another accounts directory. Nor can it pick an account through a profile it carries: `account:` and `codex_home:` are honoured only in `~/.lionagi/agents` (see [Choosing an account](#choosing-an-account)).

The directory holds two kinds of entry:

| Entry | Provider | Credential |
| --- | --- | --- |
| `claude-<name>` (a file) | Claude Code | One token, read from the file and stripped of surrounding whitespace. |
| `[claude_code.<name>]` in `accounts.toml` | Claude Code | Exactly one of `keychain = { service = "...", account = "..." }` or `dotenv = { file = "/abs/path/.env", var = "NAME" }`. |
| `[codex.<name>]` in `accounts.toml` | Codex | `home = "/abs/path"`. |

Any of the three may also set `max_concurrent = N`, a whole number of 1 or more: at most `N` CLI agents on that account run at once on this machine, on top of the machine-wide caps (ADR-0133, account pool amendment). A `claude-<name>` file takes its cap from a `[claude_code.<name>]` table that holds only `max_concurrent`; any other key in that table defines the account a second time and is refused. A `max_concurrent` that is not a whole number of at least 1 refuses the account when it is resolved, so it never reads as no cap. Without the key the account has no cap of its own.

**(design choice)** One name may serve both providers: a `claude-work` file and a `[codex.work]` table can coexist. A name defined twice for the same provider (a file and a table) is refused.

A `claude-<name>` file holds a token, so the directory is as private as any login store. `accounts.toml` holds no secret, and no config, profile or run record ever holds a token:

- A keychain row names the item, not its value.
- A `.env` row names the file and the variable, not the value.
- A token is read only when a child is spawned.

A sandboxed Claude Code child, an API-model leg's write set (`api_tools: write`) and a confined gemini-cli process are each denied reading every sign-in the directory keeps or names: the directory itself, the token files in it, each `.env` file a row reads, and each Codex home as a whole. The three take the list from one function, `credential_deny_read` in the child sandbox module (the write set and gemini-cli through `configured_deny_read`, which adds the settings' own `child_sandbox.deny_read` entries). Each is denied as written and at the path it resolves to, every link on the way included, because the sandbox matches the path a read resolves to. A Codex home's `config.toml` can hold provider keys and MCP server `env` values besides the sign-in in its `auth.json`, and a Claude Code child has no use for any of it. An `accounts.toml` that cannot be read refuses the child's sandbox policy, and the launch of the other two, because its sign-ins could not be named. Each Codex home a profile under `~/.lionagi/agents` names in `codex_home:` is on the list too. Every name there is resolved the way a leg resolves it, so a file spelled `r.MD` that a leg loads on a case-insensitive volume is read as well. A profile there that cannot be read, or that the profile loader refuses for any of its settings, refuses the same way, naming the file; a profile whose frontmatter is not valid YAML has all its settings ignored by a leg too, so it names no home and adds nothing. When `LIONAGI_HOME` or `LIONAGI_LOGINS_DIR` points a run elsewhere, the sign-ins kept in `~/.lionagi/logins`, or in the directory `~/.lionagi/.env` names, stay on the list beside those of the directory in use, and so do `~/.lionagi/.env` and the Studio daemon's socket directory under `~/.lionagi`; an `accounts.toml` there that cannot be read refuses in the same way. A Codex home named only by `agent_env`, with no row and no global profile, is not on the list, so any of the three can read it.

**Limit: a keychain row is readable by a sandboxed Claude Code child.** A keychain item is not a file, so the deny list cannot cover it. This process reads the item with `/usr/bin/security` and no prompt, which means the item's access list admits that binary. Claude Code's sandbox lets a child run the same binary and reach the keychain service, so the child can read any keychain row's token the same way. Measured on macOS with Claude Code 2.1.328 and the sandbox settings this package generates: a throwaway item was readable from the child. In the same child, a read of a listed Codex home was refused by the operating system. Until the child's sandbox cuts its reach to the keychain service, a token that must stay out of a Claude Code child's reach belongs in a token file or a `.env` row, not a keychain row. Cutting that reach may also stop Claude Code reading its own sign-in from the keychain, so it is left for its own change.

**A Codex child is denied the same reads.** Under the child sandbox a Codex child runs under a permission profile (ADR-0133, D5 amendment) whose deny list is the one above: the accounts directory, each token file and each `.env` file a row reads, each Codex home a profile names, and the child's own Codex home as the child's environment names it. The profile is enforced by the installed codex, and a codex build that did not enforce it would leave the child unconfined, so a launch refuses unless a record shows that this binary, at this version, denied a canary read and passed every other check. The record is written by `python -m lionhub.providers.openai.codex_sandbox_probe` and lives in a directory the child sandbox does not let a child edit. A keychain item is not a file, so the deny list cannot cover it for a Codex child either; whether a Codex child can reach the keychain service has not been measured, and a token that must stay out of its reach belongs in a token file or a `.env` row. The probe also connects to a unix socket inside a denied path, beside a control socket outside it, and a launch refuses unless the denied connect was refused and the control connect succeeded. The arm measures its own socket; a socket elsewhere, the Studio daemon's reconnect socket among them, is covered only where it lies inside a denied path.

## Choosing an account

| Where | Key | Precedence |
| --- | --- | --- |
| `li agent --account <name>` | a name | Wins over the profile. |
| Agent profile frontmatter | `account: <name>` | Used when no flag is given. |
| Agent profile frontmatter | `codex_home: /abs/path` | Used when no flag is given. A Codex home named directly, with no entry in the directory. |
| Agent profile frontmatter | `account_fallback: [name, ...]` | With `account`: the accounts a new run moves to when `account` refuses its first turn for quota (below). Not read when the flag is given. |

The orchestrator takes the account or Codex home of its own profile. A cloned
worker keeps that selection. An independently built worker takes its selection
only from its own profile.

- A model override such as `--workers` keeps the worker's profile, including its
  account or home. That selection must work with the chosen provider.
- With no worker profile, a model override gets no account or home from the
  orchestrator. A bare worker also has no profile.

**(design choice)** The profile keys are honoured only in a profile under `~/.lionagi/agents`. A profile found in a project's own `.lionagi/agents`, which is searched first, or in a plugin, comes with that checkout or plugin, so one that sets `account` or `codex_home` is refused, naming the file and the key, and the leg does not start. It is refused rather than read without the key: read without it, the leg would run on the machine's own login, which hides the attempt and is the wrong account anyway. For the same reason, a project profile without either key is refused when it hides a global profile of the same name that sets one: found first, it would move the role off the operator's account. It is refused too when the global profile of that name is a symlink whose target cannot be read, or cannot itself be read or loaded, because whether it names an account cannot be checked. The profile list (`li agent --list-profiles` and the MCP roster) leaves a refused profile out and lists every other role; the refused profile is named with the reason in a warning on stderr, and the MCP roster also returns it in a `refused` list.

A profile that sets both `account` and `codex_home` is refused. So is a malformed name, or a `codex_home` that is relative or starts with `~`. **(design choice)** Each of these is refused when the profile is read, rather than read as unset: an unset account runs the leg on the machine's own login, which is the wrong account rather than a smaller setting.

A profile that names one or more `account_connectors` or sets `contain_account_integrations: false` must also be in the user's `~/.lionagi/agents` directory.

Account names are lowercase letters, digits, `_` and `-`, and start with a letter or a digit.

## Moving off an account that ran out

**(design choice)** A profile that sets `account` may also set `account_fallback: [name, ...]`, the accounts a new `li agent` run moves to, in order, when its account refuses the run's first turn for quota. Nothing moves unless a profile sets the key, and only a profile sets it: no flag or MCP argument does, so no caller can widen the accounts a run spends. `--account`, or the MCP `account` argument, pins the run to that account and the list is not read.

- **Read.** The key is refused when the profile is read if it is not a list of account names, repeats a name, names the profile's own `account`, or the profile sets no `account`. In a project or plugin profile it is refused as `account` is.
- **Checked at launch.** Before any run is allocated, each name must be an account of the run's own provider, and the run must be a Claude Code or a Codex one. A run on any other provider whose profile sets the key is refused. Either refusal names the profile file, the key and the reason.
- **When it moves.** Only on a quota refusal (`ProviderQuotaError`, `ProviderQuotaExhaustedError` included) of the run's first turn, before anything came back: the turn added nothing to the branch but its prompt, and the error carries no reply text. Every other failure ends the run as before, and so does a quota refusal after a reply, on a resumed branch, or on the last listed account. A move that cannot be made, because the next name no longer resolves or the model does not take its environment, ends the run with the quota error and one line saying why.
- **The move.** The next account's environment is put on the branch's model, the session id the refused account reported is cleared, the refused prompt is removed from the branch, the branch is saved, and the prompt is sent again. Each account is tried once at most, so a run makes at most one attempt more than the list is long.
- **A Codex move.** A Codex account is a home, and the model's config profile, its default effort and the generated MCP profile all live in it, so the run's model is built again on the next account by the launch's own steps: the profile's model and the home's `config.toml` are read from the next home, the generated MCP profile is written there, the model is refused if that account does not list it, and it takes the profile's read holds and the run's scratch directory as the launch's model did. The refused model is closed, and the generated profiles this run wrote in the refused home are removed; those of another run on that account stay, whether that run is in another process or in this one. No Codex thread is resumed: each turn renders the branch's messages into its prompt, so the first turn on the next account starts a new thread that still carries every message the branch holds. When the model cannot be built on the next account, the run ends with the quota error, and both the printed line and the attempt's record say why it did not move.
- **Records.** `run.json` lists each attempt in order as `account_attempts`: `account` and `account_provider`, and for an attempt that failed, the run reason it failed with (`reason`), the error class (`error_class`) and, when the provider gave one, `retry_after_seconds`. A Codex attempt also names its home (`codex_home`), the model it ran (`model`) and the effort the run asked for (`effort`, null when the home's `config.toml` decides it). An attempt the run did not move away from names the account it did not move to and why (`not_moved_to`). The top-level `account` names the account the run ended on. Each move is appended to the saved branch's account list, so `account_history` lists it and a later resume stays on that account. Each move prints one line, and a run that moved prints the accounts it tried, in order.
- **The state store** lists one prompt per attempt for a run that moved, because it records what was sent and the refused prompt was sent. The saved branch, which a resume reads, holds the prompt once.
- **Workers.** A flow or fan-out orchestrator or worker whose profile sets the key runs on `account` and does not move; it prints one line saying so.

## What the child gets

- **Claude Code.**
  - `CLAUDE_CODE_OAUTH_TOKEN` is set to the account's token.
  - The variables that would outrank it are removed from the child's environment:
    - an API key or bearer token: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`;
    - a credential handed another way: `CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR`, `CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR`, `CLAUDE_CODE_OAUTH_REFRESH_TOKEN`, `CLAUDE_CODE_SESSION_ACCESS_TOKEN`;
    - a backend switch: `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, `CLAUDE_CODE_USE_FOUNDRY`, `CLAUDE_CODE_USE_GATEWAY`, `CLAUDE_CODE_USE_MANTLE`, `CLAUDE_CODE_USE_ANTHROPIC_AWS`, `CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD`.
  - The configured secret lookup is told to skip those names, so it cannot put one back. It fills only a name the child lacks, so it never replaces the token.
  - All other variables pass through as before, `ANTHROPIC_BASE_URL` included. An `apiKeyHelper` in a Claude Code settings file is not an environment variable and is not removed here.
- **Codex.**
  - `CODEX_HOME` is set to the home's real path, so a symlinked name and its target are the same home.
  - The home must be absolute as written and must be an existing directory.
  - The variables by which Codex signs in from the environment, `OPENAI_API_KEY`, `CODEX_API_KEY` and `CODEX_ACCESS_TOKEN`, are removed, and the secret lookup skips them, so the home's own sign-in decides the account.

This process makes its own codex reads from the child's home, never from its own:

- the codex config profile a model name refers to;
- the default reasoning effort derived from `config.toml`;
- the generated profile that carries MCP servers' `env` and `http_headers`, which is written into the child's home where codex looks for `-p <name>`.

Containment acts on the chosen home. `contain_account_integrations` turns off the connectors of the account signed in there. Which parts of the home a leg uses depends on how it starts:

| Part of the home | `li agent` leg | Flow or fan-out worker |
| --- | --- | --- |
| Sign-in (`auth.json`) | Used. | Used. |
| `config.toml` | Loaded, unless the leg runs with an empty MCP server set (`--no-mcp-config`, or a role with `mcp: none`), which sets `ignore_user_config`. | Skipped: `ignore_user_config` is always set. Its sandbox settings and its hook and project trust records are passed on the command line instead. |
| Hooks (`hooks.json`) | Run as codex runs them; with `ignore_user_config` set, as on a worker. | Run where the skipped `config.toml` trusts them. A `config.toml` that declares hooks itself refuses the run. |
| Sessions | Written under the home. | Written under the home. |

So a home's `config.toml` (its model profiles, MCP servers and default effort) does not apply to a worker.

For a codex agent, `create_agent(agent_env={"CODEX_HOME": ...})` follows the same rule. For any other agent `CODEX_HOME` is an ordinary variable, passed through unchecked. `HOME` stays refused for a codex agent, because it moves every tool's configuration, not only codex's.

## Records

`run.json` and the saved branch record:

- `account` and `account_provider` for a named account, and `codex_home` too when the account is a Codex one;
- `codex_home` and `account_provider` for a home named directly.

No token is recorded.

### Usage windows

`li stats accounts`, and the MCP read verb `stats.accounts`, show for each declared account the usage windows its provider last reported. Neither asks a provider anything: each figure is a report the provider already wrote down.

- **Codex.** The newest `token_count` record that carries `rate_limits`, in the newest 16 rollouts (`sessions/**/rollout-*.jsonl`) under the account's home, read from the last MiB of each. Each window is named by its length in `window_minutes`, as the record names it: which of `primary` and `secondary` holds the shorter window is not fixed, and either may be null. A window shows `used_percent` and its reset time.
- **Claude Code.** Its stream reports the account's windows in a `rate_limit_event`. An agent run records the newest report it received during the run in its `run.json` as `rate_limit`: `{"observed_at": <when it was read>, "info": <the report as sent>}`. The view takes the newest such report across the newest 500 run directories for each account. Window names (`seven_day`, `five_hour`, ...) are the stream's own and are shown as they come. The scale of `utilization` has not been established, so each window says `utilization_scale: "unknown"`; read it beside the window's `status`.

An account with no report says so (`not_found`), as does one whose report could not be read (`unreadable`) or is in a shape the view does not know (`malformed`); none of these reads as zero use. A row names the account and its provider, never where its credential or home is.

A background job submitted through the MCP server records, in its job record and in `job.status` and `job.list`, the `account` and `account_provider` its submission asked for: the `account` argument, else the profile's `account`, with the account table its model's provider uses. A profile `codex_home` with no name records `account_provider` `codex` and no `account`. A resumed submission that names no model records no provider, because the branch decides it. What the run then resolved is in its `run.json`, as above. The MCP verb `account.list` reads both: one row per declared account with its source kind, `max_concurrent`, the slots its admission pool holds, and the running jobs, the jobs ended in the last 24 hours and the last usage-limit refusal recorded on it, never where its credential is kept. A refused attempt of a run that moved counts for the account that refused it. Job records written before jobs carried an account count for none.

A resume runs on the account the branch last ran on.

- **Codex. (design choice)** A codex session lives under the home it ran in, so a resume runs in that home. A resume may name another account only if that account's home is the same one; naming an account on another home is refused, and so is resuming on an account that has been pointed at another home since the branch ran on it. A branch that ran on no named account and no home is not moved onto one.
- **Claude Code.** A resume may name a different account, because the transcript is kept on this machine, not under the login, so a session can move off an account that has run out.
- **Either provider.** The saved branch keeps its starting selection and appends
  each new account name. A later resume without `--account` stays on the latest
  selection. The run's `account_history` in `run.json` lists the names in order.
  A `null` entry means there was no named account. It can denote the machine's
  login or a Codex home set directly. Naming that same home on resume records
  the new name and reports that the home stayed the same. Other moves report
  the change of account.
- A resume that names an account for a model that takes none, such as the Gemini CLI, is refused.

## Refusals

There is no fallback to the machine's own login, and none to another account unless the profile sets `account_fallback` (above). **(design choice)** Each of the following refuses the launch, naming the entry, file, variable or keychain item:

- an account name with no entry for the agent's provider;
- an account on a provider that takes none (an API model, the Gemini CLI);
- an unreadable or malformed `accounts.toml`;
- an empty or all-whitespace token, a missing or dangling token file, a missing `.env` file, a `.env` file that does not set the variable;
- a Codex home that is gone.

Agent launches, resumes, account fallback, orchestrators, workers and interactive sessions resolve keychain credentials on a [worker thread](run-sync.md). While an access prompt is pending, the event loop can serve other tasks.

The keychain is read with `/usr/bin/security find-generic-password -s <service> -a <account> -w` and a 10-second limit. Each of the following refuses, naming the item:

- the item is missing (exit 44);
- any other non-zero exit, such as a locked keychain;
- output that is not text;
- no answer within the limit, as when an access prompt waits;
- the platform is not macOS.

The tool's own output is never logged.

## Not in this cut

- **(design choice)** An account is never chosen automatically by remaining quota. Recording which account each leg ran on comes first. A run that moves takes the profile's order.
- A Codex run does not move to another account: its model would have to be rebuilt in the other account's home.
