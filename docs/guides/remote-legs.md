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
| `LIONAGI_STUDIO_LEG_HOST_MAX_STORE_BYTES` | The most bytes the blob store may hold in total (default 4 GiB). Every write in progress, an upload or a kept output, counts at its full length from the moment it starts. An upload that would pass the total receives HTTP 507; an output that would pass it is not kept (`store_full`). |
| `LIONAGI_STUDIO_LEG_HOST_HOLD_LOCK` | Optional absolute path to a regular advisory lock file coordinated with a benchmark runner. An empty or relative value, or a host without POSIX advisory locking, refuses startup. Leave it unset to disable the check. |

When a hold lock is configured, admission tries a nonblocking shared lock before taking a
launch slot. If an exclusive holder is present, a launch receives HTTP 503 with the path.
A missing file is logged and admission continues. Other file or lock errors receive HTTP 503 with the
path and errno. A value that becomes empty or relative after startup refuses each launch with
HTTP 503 naming `LIONAGI_STUDIO_LEG_HOST_HOLD_LOCK`. In-process callers of the daemon's launch
service, such as an attached application, receive each of these refusals as
`lionhub.serve.daemon.leg_host.HoldLockError`. Studio opens the file read-only and releases
the probe immediately, so it never creates the lock file or holds it for the life of a leg. The authenticated launch capabilities
response includes the boolean `hold_lock`, which reports whether a leg host has configured the
check, valid or not.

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
the inputs. The checks and uploads for one launch share a connection while the host keeps
it open. The next request after a clean close reconnects and repeats the peer check. A failed
upload stops the launch without retrying the request.
`--output PATH`, repeatable, brings back the file the leg leaves at `PATH` in its worktree (see
"What a leg hands back"). `li remote run` cancels a launch whose response does not confirm the
outputs, and after the leg ends writes each one under `--output-dir` (default: the artifacts
directory of the local run that records it, see "Where a remote run is recorded") at its path. A file is written only if it is new: one that
exists is not overwritten. It is kept only once its size and SHA-256 match what the host
recorded. Each output prints one line on stderr, its local path or why it was not kept, and the
command exits non-zero when any output was not brought back, even if the leg completed.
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
  `action_head`, `action_account`, `action_inputs` and `action_outputs`. That covers `action_cwd` (only a worktree the daemon made is a working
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
- an invalid `action_account` name, a missing entry for the profile's provider, a duplicate
  definition or an invalid or unreadable registry. The refusal distinguishes these cases
  without disclosing host paths. For a file-backed account the host checks the entry at
  launch and the leg reads the token when it runs. An unreadable token fails the leg.
  A launch that names no account runs on the account its role names, if any. Any caller
  holding the bearer may name any account in the host's accounts directory, including one
  no profile names.
- an `action_inputs` that is not a list of at most 64 entries of the form
  `{"path": ..., "sha256": ...}`, or that names a digest the host does not hold, or inputs that
  together hold more than 256 MiB. Each `path` is relative, its parts separated by `/`. Each part
  is 1 to 255 characters from `A-Z a-z 0-9 . _ -`, and is not `.` or `..`. No part is `.git`,
  `.lionagi`, `.mcp.json` or `.claude`, compared without regard to case. The whole path is at most
  1024 characters. Two inputs may not name the same path, or a path and a path inside it, again
  compared without regard to case.
- an `action_outputs` that is not a list of at most 64 paths, each in the grammar above, again
  with no two the same and none inside another.

A daemon that is not in leg-host mode refuses `action_repo`, `action_head`, `action_account`,
`action_inputs` and `action_outputs` with 422, so a launch never runs without what it named.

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
  a tracked symbolic link to a directory cannot carry an input outside the worktree. The bytes
  are hashed as they are read from the store, and the copy is removed if they do not match its
  digest. Mode 0444 is a permission bit: a leg running as the host's
  account can change it, so an input is the leg's to read, not a file it cannot alter.

  Uploads are kept by digest in `~/.lionagi/leg_blobs` under the host's account, outside every
  worktree and outside every path a leg's sandbox lets it write. An upload must carry
  `Content-Length` and `Content-Type: application/octet-stream`; it is refused with 411 without
  the length, with 415 without that type, and with 422 when the body is not exactly that long or does not hash to the digest
  it is sent to. The size limits hold on the bytes as they arrive, and an upload is renamed to its
  digest only once it checks out. Before an upload or a launch, at most once a minute, the host
  removes blobs that no upload, presence check or launch has used for 7 days, and uploads left
  unfinished for a day.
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

### Before the first named launch

The file rules cover the configured locations. If you set `LIONAGI_HOME` or
`LIONAGI_LOGINS_DIR`, check for old credentials in `~/.lionagi/.env` and
`~/.lionagi/logins`. Remove unused copies from any former location before the
first named launch. Moving the active location can leave those copies outside the
default read restrictions.

A keychain item is outside file-based read restrictions. A child may still have
access to the item. See the [keychain limit](../internals/subscription-accounts.md)
when choosing how to store a login.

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

An older daemon may have copied transcripts into the store before mirroring was disabled.
On startup a leg host counts sessions with matching Claude Code or Codex mirror identities.
Look on standard error after the two lines above. A positive count produces one warning,
for example `Leg host found mirrored sessions (7). Check the store before sharing it.`
Zero produces no extra line. If the check fails or times out, the warning reads
`Leg host could not check for mirrored sessions`. The check reads only identity fields,
leaves all records in place and allows startup to continue. Incomplete records can escape
the count. Use a separate store if the current one may contain private sessions.

## What a leg hands back

- **Its result**: the last 1 MiB of its standard output, served by
  `GET /api/launches/{id}/result`, with `truncated` set when more was written.
- **The outputs it was launched with.** When the leg ends, whether it completed, failed, timed out
  or was cancelled, and before its worktree is removed, the host keeps each named path in the blob
  store by its SHA-256. It does so only once every process in the leg's process group has ended.
  After the leg's own process is reaped, the host asks whether anything is left in its process
  group. If something is, and a process there carries the marker the host put in the leg's
  environment, the whole group is sent SIGTERM and then SIGKILL. A group whose remaining processes
  carry no marker the host can read is never signalled, and its outputs are not read. A process
  that left the group with `setsid` is not seen by this check, and the checks on each file below
  are what hold against it.

  Each path is entered without following a symbolic link, as inputs are, and must be a regular
  file with one link on the worktree's own device. Its size must be within the per-blob limit and
  within 256 MiB for all of a launch's outputs together. Exactly that many bytes are copied and
  hashed, and the file must not have changed size or modification time by the end of the copy.

  The result's `outputs` is null until then, and afterwards holds one entry per path, either
  `{"path": ..., "sha256": ..., "size": N}` or `{"path": ..., "error": ...}`:

  | `error` | Meaning |
  | --- | --- |
  | `absent` | nothing is at the path, or a directory on it is not a directory |
  | `symlink` | the path or a directory on it is a symbolic link |
  | `not_regular` | the path is a directory, a pipe or another non-regular file |
  | `hard_linked` | the file has more than one link; a leg could link a file it cannot read into its tree, and the host reads outside the leg's sandbox |
  | `other_device` | the file is on another device than the worktree |
  | `too_large` | the file passes the per-blob limit, or what is left of the 256 MiB |
  | `store_full` | keeping it would take the store past its total |
  | `changed` | the file changed while it was copied |
  | `unreadable` | the file, or the worktree, could not be read |
  | `still_running` | on every path: a process of the leg was still running |
  | `not_run` | on every path: the leg never started |

  A kept output is read with `GET /api/leg-blobs/{sha256}` and follows the store's retention
  like an upload. An output that could not be kept never changes the leg's status.

## Where a remote run is recorded

On the leg host, the launch invocation records `repo` and `head` in `node_metadata`.
When the caller names an account, `account` holds only the requested label. The host
omits that key when no account was requested, even if the profile selects one.

`li remote run` records each run it starts on the caller's machine twice: a local run, listed by
`li runs`, whose `run.json` has kind `remote` and names the remote, repository, head, account,
agent and remote invocation id, and a row in the state database with skill `remote`, listed by
`li monitor`. Both read `running` until the remote's own terminal status has been read, so
neither shows a run as ended while it goes on there. Neither holds the token.

- **`li kill` on the row** cancels the remote leg, waits up to 60 seconds for it to end and closes
  the row with the status the remote reports. If the remote cannot be reached, refuses, or the
  leg has not ended in time, nothing is closed and the command exits non-zero saying the leg was
  not stopped. `li kill --dry-run` says what it would ask. No process on the caller's machine is
  signalled.
- **`li kill --all-stale` and the stale-invocation reaper skip these rows.** No process of the
  run lives on the caller's machine, so neither can judge it.
- **When `li remote run` itself has died**, its row is closed by the next `li remote` command for
  that remote: from the remote's record when the leg has ended, as failed when the remote has no
  record of it, and not at all while the leg still runs. That command never cancels the leg.

## What a leg host does not return

- **Files a leg writes die with its worktree**, except the outputs it was launched with.

## Protocol

| Route | Purpose |
|---|---|
| `GET /api/launches/capabilities` | `{"leg_host": true, "pinned_head": true, "named_account": true, "inputs": true, "max_inputs": 64, "outputs": true, "max_outputs": 64, "max_blob_bytes": N, "max_concurrent": N}`; `li remote` refuses a daemon that is not a leg host, refuses `--account` on one without `named_account`, `--input` on one without `inputs`, and `--output` on one without `outputs` |
| `GET /api/leg-blobs/{sha256}/stat` | `{"sha256": ..., "present": true or false, "size": N or null}`; a blob it finds is marked used |
| `GET /api/leg-blobs/{sha256}` | the blob's bytes, `application/octet-stream` with `Content-Length`; 404 when the host does not hold it; a blob read is marked used |
| `PUT /api/leg-blobs/{sha256}` | upload one input; answers `{"sha256": ..., "size": N, "stored": true}`, or `"stored": false` when the host already held it (the body is then not read, and the blob is marked used) |
| `POST /api/launches/` | start a leg; the 202 echoes `action_head`, `action_account` when the launch named one, and `action_inputs` and `action_outputs` when it named any |
| `GET /api/invocations/{id}` | status |
| `GET /api/launches/{id}/result` | the result once the leg has exited, and `outputs` once they are kept |
| `POST /api/invocations/{id}/cancel` | stop the leg |
