# Remote legs: running agent legs on another machine

A Studio daemon started in **leg-host mode** runs agent legs for a caller on another machine.
It accepts one kind of work: an `agent` launch naming a repository it serves and a full commit.
It runs that work in a detached worktree it checks out itself, and keeps the leg's final
output for the caller. `li remote` is the client.

Leg-host mode trusts the caller with the daemon's bearer, and with nothing else. Everything a
leg-host daemon holds (its login, its configuration, its other repositories) stays out of the
leg's reach, and every request outside that one shape is refused.

## Setting up a leg host

On the machine that runs the legs, under the account they run as:

1. Install lionagi, and log in to the Claude Code CLI there.
2. Configure the repositories it serves in `~/.lionagi/leg_repos.yaml`. Both paths are absolute.
   The clone's `origin` is the only remote the host fetches from.

    ```yaml
    lionagi:
      clone: /home/agent/repos/lionagi
      worktrees: /home/agent/leg-worktrees/lionagi
    ```

3. Put the agent profiles legs may run as in `~/.lionagi/agents/`. They must be Claude Code
   profiles (`model: claude_code/...`).
4. Start Studio with:

    ```bash
    LIONAGI_STUDIO_LEG_HOST=1 \
    LIONAGI_STUDIO_AUTH_TOKEN=<a long random token> \
    li studio --host <the host's tailnet address>
    ```

    The address goes in `--host`. `li studio` binds `127.0.0.1` unless `--host` names another
    address, whatever `LIONAGI_STUDIO_HOST` holds.

| Environment variable | Leg-host admission |
| --- | --- |
| `LIONAGI_STUDIO_LEG_HOST_MAX_LAUNCHES` | Maximum concurrent legs (default 2). A launch beyond it receives HTTP 429. |
| `LIONAGI_STUDIO_LEG_HOST_MAX_BLOB_BYTES` | The most bytes one uploaded input may hold (default 64 MiB). A larger upload receives HTTP 413. |
| `LIONAGI_STUDIO_LEG_HOST_MAX_STORE_BYTES` | The most bytes the input store may hold in total, unfinished uploads included (default 4 GiB). An upload that would pass it receives HTTP 507. |
| `LIONAGI_STUDIO_LEG_HOST_HOLD_LOCK` | Optional absolute path to a regular advisory lock file coordinated with a benchmark runner. An empty or relative value, or a host without POSIX advisory locking, refuses startup. Leave it unset to disable the check. |

When a hold lock is configured, admission tries a nonblocking shared lock before taking a
launch slot. If an exclusive holder is present, a launch receives HTTP 503 with the path.
A missing file is logged and admission continues. Other file or lock errors receive HTTP 503 with the
path and errno. Studio opens the file read-only and releases the probe immediately, so it never
creates the lock file or holds it for the life of a leg. The authenticated launch capabilities
response includes the boolean `hold_lock`, which reports whether a leg host has configured the
check.

## Calling it

On the caller's machine, name the remote in `~/.lionagi/remotes.yaml`. The file holds the URL
and the name of the variable that carries the token, never the token itself:

```yaml
legbox:
  url: http://legbox:8765
  token_env: LIONAGI_REMOTE_LEGBOX_TOKEN
```

```bash
export LIONAGI_REMOTE_LEGBOX_TOKEN=<the leg host's token>
li remote run legbox -a reviewer --repo lionagi --head <40-hex commit> "Review the change at HEAD."
```

Over plain `http` the remote must answer from a loopback or tailnet address, read off the
connected socket before the token is sent. `li remote` sends that address as the `Host` header,
the one name a leg host bound to it admits. Proxies and redirects are never followed.

`li remote run` waits for the leg and prints its result. Ctrl-C cancels the remote leg.
`--account <name>` runs the leg on that subscription account on the leg host instead of the one
its profile names; a launch whose response does not confirm the account is cancelled.
`--input LOCAL PATH`, repeatable, hands the leg the file `LOCAL` at `PATH` in its worktree (see
"What a leg is handed"). `li remote run` hashes the file, asks the host whether it holds that
digest, uploads it only when it does not, and cancels a launch whose response does not confirm
the inputs.
`li remote status`, `li remote output` and `li remote cancel` take an invocation id.

## What a leg host refuses

Each of these is refused before an invocation is recorded or a process starts.

**At start-up.** The daemon does not start in leg-host mode when:

- `LIONAGI_STUDIO_AUTH_TOKEN` is unset;
- it would listen on an address that is neither loopback nor a tailnet address
  (100.64.0.0/10, fd7a:115c:a1e0::/48);
- `~/.lionagi/.mcp.json` or `~/.claude.json` names an MCP server;
- the Codex `config.toml` under the leg's default home (`$HOME/.codex`) or a
  registered `[codex.<name>]` home names an MCP server, including a disabled one.
  An unreadable config or account registry also prevents startup. A missing config
  declares no servers. The daemon's own `CODEX_HOME` is outside the leg environment.
- `leg_repos.yaml` configures no repository;
- the child sandbox is disabled in `~/.lionagi/settings.yaml`, or its settings do not resolve.

At start-up it also removes worktrees left behind by an earlier run.

For a Codex request with an explicitly empty MCP grant, the final command must
ignore the user configuration or explicitly disable each configured server.
If neither can be confirmed, the request fails before the provider process starts.

**On a launch** (answered 422):

- any `action_kind` other than `agent`;
- any request field other than `action_kind`, `action_agent`, `action_prompt`, `action_repo`,
  `action_head`, `action_account` and `action_inputs`. That covers `action_cwd` (only a worktree the daemon made is a working
  directory there), `action_model` (the profile decides the model), extra arguments and a
  project;
- an `action_agent` that is not a bare name (`[a-z0-9_-]+`). The name is resolved only in the
  host's own `~/.lionagi/agents`; a repository's own `.lionagi/agents` is never searched;
- a profile whose provider is not `claude_code`, or that names no model. Other providers' child
  processes have no measured read denial for the account's credential files;
- a profile the child sandbox exempts from any default read denial (`allow_read`);
- an `action_head` that is not exactly 40 lowercase hex characters. Branch names, tags and
  short hashes are refused;
- an `action_repo` the host does not serve;
- an `action_account` that is not a valid account name, or that has no entry for the profile's
  provider in the host's accounts directory (see `docs/internals/subscription-accounts.md`). The
  refusal names no path on the host. The credential is read only by the leg, so an entry whose
  token cannot be read fails the leg rather than the launch. A launch that names no account runs
  on the account its role names, if any. Any caller holding the bearer may name any account in
  the host's accounts directory, including one no profile names.
- an `action_inputs` that is not a list of at most 64 entries of the form
  `{"path": ..., "sha256": ...}`, or that names a digest the host does not hold, or inputs that
  together hold more than 256 MiB. Each `path` is relative, its parts separated by `/`. Each part
  is 1 to 255 characters from `A-Z a-z 0-9 . _ -`, and is not `.` or `..`. No part is `.git`,
  `.lionagi`, `.mcp.json` or `.claude`, compared without regard to case. The whole path is at most
  1024 characters. Two inputs may not name the same path, or a path and a path inside it, again
  compared without regard to case.

**When the leg starts** (the invocation fails with the reason):

- a head the clone cannot fetch from its `origin`;
- a worktree whose checkout is not at the requested head;
- an input whose path the checkout already has, or whose directories cannot be entered without
  following a symbolic link the checkout carries, or whose copy no longer hashes to its digest;
- a tree that carries configuration a leg would load: `.lionagi/`, `.mcp.json` or `.claude/`.

**Every other write route** answers 403. A caller holding the bearer can upload inputs, launch,
read and cancel, nothing more. A caller without it gets 401 from every route except `/health`.

## What a leg is handed

- **A working tree**: `<worktrees>/<invocation id>`, checked out detached at the requested head and
  removed when the leg ends, whether it completed, failed, timed out or was cancelled. Removal
  touches only that path, through `git worktree remove`. Before every leg launch the daemon also
  removes leftover worktrees whose invocation is no longer running.
- **Its inputs**, each placed at its path after the checkout and before the check for
  configuration a leg would load, so that check sees them. Each is a new file of mode 0444,
  created without following a symbolic link and never over a path the checkout has. Directories
  an input needs are created and entered one part at a time, again without following a link, so
  a tracked symbolic link to a directory cannot carry an input outside the worktree. The copy is
  hashed again after it is written. Mode 0444 is a permission bit: a leg running as the host's
  account can change it, so an input is the leg's to read, not a file it cannot alter.

  Uploads are kept by digest in `~/.lionagi/leg_blobs` under the host's account, outside every
  worktree and outside every path a leg's sandbox lets it write. An upload must carry
  `Content-Length` and `Content-Type: application/octet-stream`; it is refused with 411 without
  the length, with 415 without that type, and with 422 when the body is not exactly that long or does not hash to the digest
  it is sent to. The size limits hold on the bytes as they arrive, and an upload is renamed to its
  digest only once it checks out. Before each upload and each launch the host removes blobs that
  no upload, presence check or launch has used for 7 days, and uploads left unfinished for a day.
  It never removes a blob that a launch being set up or a running leg names.
- **An environment built from an allow-list**: `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG`,
  `LC_ALL`, `LC_CTYPE`, `TERM`, `TMPDIR`, `CLAUDE_CODE_OAUTH_TOKEN` when the daemon has it, and
  `LIONAGI_HOME` and `LIONAGI_LOGINS_DIR` when the daemon has them, so the leg finds its accounts in
  the directory the daemon checked a named account against.
  The daemon's bearer, any `LIONAGI_REMOTE_*` variable and every other credential variable stay
  with the daemon. lionagi then removes every credential-named variable other than the provider's
  own login from the Claude Code process it starts, on any machine. Claude Code withholds
  `CLAUDE_CODE_OAUTH_TOKEN` from the processes it starts (observed with Claude Code 2.1.325), so
  the Claude login is the one credential the leg's Claude Code holds, and it is not in the
  environment of the commands it runs. Measured with Claude Code 2.1.325 on a leg host started
  with both `CLAUDE_CODE_OAUTH_TOKEN` and `LIONAGI_STUDIO_AUTH_TOKEN` set:

  - The Claude login reaches the leg's Claude Code through that variable. The same host started
    without it ran a leg that answered "Not logged in", and with it the leg completed.
  - From the leg's own Bash tool, each of these commands, run as written, printed the value shown:

    ```text
    /usr/bin/python3 -I -c "import os; print('CLAUDE_CODE_OAUTH_TOKEN' in os.environ)"    False
    /usr/bin/python3 -I -c "import os; print('LIONAGI_STUDIO_AUTH_TOKEN' in os.environ)"  False
    /usr/bin/python3 -I -c "import os; print('HOME' in os.environ)"                       True
    ```

    The leg's profile allowed these commands with `allowed_tools:
    ["Bash(/usr/bin/python3 -I -c:*)"]`; a non-interactive leg otherwise asks approval for them.
    That rule matches by prefix, so it admits any Python program passed to `-c`. Put it on a
    probe profile used only for this check, never on a working leg profile.

    These commands read the environment only. Whether a leg can read a login from a file or the
    keychain depends on the child sandbox below, which this measurement does not cover.
  - In that leg, Claude Code refused `test -n "$CLAUDE_CODE_OAUTH_TOKEN"` before running it ("A
    variable in this command can't be checked before it runs"), so a check in that form records
    no reading at all, neither present nor absent.
- **No MCP servers**: the leg runs with `--no-mcp-config`, and the start-up check above refuses a
  host that configures any.
- **The child sandbox** from the host's global `~/.lionagi/settings.yaml`, which must be enabled.
  Its default read denials (credential files, `~/.secrets`, the Claude and Codex logins, and the
  other locations listed under `child_sandbox` in the CLI reference) apply to every leg; a repository's settings cannot relax them, and no profile exemption
  is accepted.

## What a leg host does not run

A leg-host daemon starts neither the scheduler engine nor the transcript mirror. The account's
schedules do not fire there, and its other Claude Code and Codex sessions are not copied into the
host's store. The boot log says so in one line each:

```text
Leg host: the scheduler engine is not started
Leg host: the transcript mirror is not started
```

Without the scheduler engine its periodic sweeps do not run either. A leg records its own end
when it exits, fails or is cancelled.

## What a leg host does not return

- **The result is the leg's final output only**: the last 1 MiB of its standard output, served by
  `GET /api/launches/{id}/result`, with `truncated` set when more was written.
- **Files a leg writes die with its worktree.** Nothing a leg leaves in its tree is kept or sent
  back.
- **Run records stay on the leg host.** The caller's own run history and `li monitor` do not show a
  remote leg.

## Protocol

| Route | Purpose |
|---|---|
| `GET /api/launches/capabilities` | `{"leg_host": true, "pinned_head": true, "named_account": true, "inputs": true, "max_inputs": 64, "max_blob_bytes": N, "max_concurrent": N}`; `li remote` refuses a daemon that is not a leg host, refuses `--account` on one without `named_account`, and refuses `--input` on one without `inputs` |
| `GET /api/leg-blobs/{sha256}/stat` | `{"sha256": ..., "present": true or false, "size": N or null}`; a blob it finds is marked used |
| `PUT /api/leg-blobs/{sha256}` | upload one input; answers `{"sha256": ..., "size": N, "stored": true}`, or `"stored": false` when the host already held it (the body is then not read, and the blob is marked used) |
| `POST /api/launches/` | start a leg; the 202 echoes `action_head`, `action_account` when the launch named one, and `action_inputs` when it named any |
| `GET /api/invocations/{id}` | status |
| `GET /api/launches/{id}/result` | the result once the leg has exited |
| `POST /api/invocations/{id}/cancel` | stop the leg |
