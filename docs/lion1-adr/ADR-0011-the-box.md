---
adr: ADR-0011
status: draft
liveness: operating (four boxes under tests and live runs, each box's answer to a missing deadline pinned, the coding tools under tests and one live console run, the box tree's bound resolved in the box, the watch under tests and on the bench; the real-box tests are opt-in)
date: "2026-09-25"
area: box
kind: new
depends_on:
  - "[[ADR-0002-the-run|ADR-0002]]"
  - "[[ADR-0003-the-bounds|ADR-0003]]"
  - "[[ADR-0005-command-handling|ADR-0005]]"
  - "[[ADR-0006-the-notification|ADR-0006]]"
  - "[[ADR-0007-the-record|ADR-0007]]"
tags:
  - adr
  - runtime
  - tools
---

# ADR-0011: The box, the coding tools and the watch

## Context

A model that reads well next needs to run what it reads, and a model that edits needs the system to
watch the tree rather than believe its claims. Four places run a model's commands: a VM over the
console's directory, a container from an evaluation image, and remote boxes on two services. This
record fixes one shape for the four, what a command may touch, the three tools a fix is found and
written with, and the watch that ends a run on the tree's evidence.

The commands are handlers ([[ADR-0005-command-handling|ADR-0005]]); the watch is a section of the
notification ([[ADR-0006-the-notification#^c3|ADR-0006/C3]]) and its gate is the job's `accept`
([[ADR-0003-the-bounds#^c4|ADR-0003/C4]]); a whole value stays whole and the view budget is the only
size control ([[ADR-0007-the-record#^c2|ADR-0007/C2]]). Source: `hub/tools/box.py`, `shell.py`,
`docker.py`, `daytona.py`, `runta.py`, `code.py`, `fs.py`, `watch.py`; the box half of
`apps/cli/lion_cli/chat.py`; `bench/swe/sandbox.py`.

## Definitions

- **box**: somewhere the model's commands run and files live, apart from this machine: a VM, a
  container or a remote sandbox, all one shape.
- **prelude**: a shell fragment every command in a box runs after, once: the environment to
  activate.
- **tree**: where the coding tools read, search and write: a directory on this machine, or the box's
  working directory.
- **coding tools**: `read_lines`, `search` and `edit`; `bash` and `python` run what they wrote.
- **watch**: the section that reports the change in a box turn by turn, and the gate on `OUT{}` that
  reads the same change.
- **source change**: the files of the box's diff that are neither tests nor new files outside a
  tracked top-level directory.
- **acceptance checks**: shell commands the model declares that fail now and must all exit 0 once
  the issue is fixed.
- **patch**: the box copy's diff since the baseline committed when the directory was pushed in.

## Assumptions

| #  | statement                                                                        | source                                                                              | if false                                       |
| -- | -------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------- | ---------------------------------------------- |
| A1 | Every box has bash, coreutils `timeout`, git and `cat`.                          | the evaluation images, `python:3.12-slim`, the console's own image                  | `exec` needs a per-box guard and a file API    |
| A2 | An `old` that occurs once is the right unit of an edit.                          | 952 bench turns; ambiguous edits refused ([[ADR-0012-the-bench\|ADR-0012]], the bench)    | line-number edits, which drift after one edit  |
| A3 | A command run after a change is the model's verification, whatever it ran.       | on the bench the run that ran nothing after its edits was wrong; resolved runs ran tests | the gate names the tests it wants         |
| A4 | The threat a sandbox answers is the host, not the network.                       | a VM with no egress cannot install from the internet; a console over a project needs to      | the network is off by default                  |
| A5 | A new file outside a tracked top-level directory is scaffolding, never the fix. | django-12273 in the 952-turn Mini-50 bench run ([[ADR-0012-the-bench#^c9\|ADR-0012/C9]]): a root `repro.py` and a new `tt/` package counted as the fix, and the settle rule stopped the run unresolved after 15 turns | a fix that adds such a file starts no clock, and the gate refuses a finish that holds nothing else |

## Claims

### C1: One shape, whatever runs the command _(enforced: mechanical)_ ^c1

- **Subject**: every box the console or the bench hands a model.
- **Violated when**: a tool branches on the box's class, a box answers `exec` without rc, stdout,
  stderr and elapsed apart, or `run` reads anything but 124 at its timeout.

`Box`: `workdir`, `prelude`, `dead`; `start`, `exec(argv, stdin, timeout, env)`, `run(cmd, timeout,
env)`, `read`, `write`, `diff`, `stop`. `exec` is one argv after the prelude, once, with the streams
apart, ended in the box at its timeout: rc 137 with `timed_out` set by the clock; no timeout is no
deadline but in the VM (S13). `run` is a shell line from `workdir` under `bash -o pipefail`, its
combined output, rc 124 at the timeout.

`BoxBase` derives `run`, `read` and `write` from `exec` and `diff` from git; a box with a file API
of its own overrides the two file verbs. `read` refuses a file that is not UTF-8, since an edit
through a lossy decode would rewrite every bad byte.

### C2: A command touches the box and no other host path, and ends at its timeout whole _(enforced: mechanical)_ ^c2

- **Subject**: every `bash` and `python` call.
- **Violated when**: a command reads or writes a host path outside the mounted directory, a hung
  command holds the turn, or stdout is cut before the model sees it.

`bash` runs one line under `bash -o pipefail -c` from the directory, so `pytest | tail` still fails
when pytest does; `python` runs source through the box's own environment. The VM mounts the
console's directory at its own path and a named volume at `/opt` for the environment and its cache,
and takes the host's time zone as `TZ`; the host's home is not there. Each command runs under the
guest's `timeout -s KILL`; the host waits fifteen seconds longer, then ends its own client.

The result is rc, stdout, stderr and elapsed, whole. The network is on by default; `--offline`
attaches a host-only network with no DNS and no egress, from which the host is still reached (S20).

### C3: Three tools over a tree, the tree may be anywhere, and an edit lands once _(enforced: mechanical)_ ^c3

- **Subject**: every `read_lines`, `search` and `edit` call.
- **Violated when**: a tool reads a path outside the tree, in a box one resolving outside `workdir`
  (S14), an edit lands more than once or where `old` was absent, or a later write carries an earlier
  read.

`read_lines(path, start, end)` returns numbered lines with the file's length, or says the file is
empty. `search(pattern, path, include)` returns `file:line:text` rows, `(no matches)` for none, and
raises on a bad pattern; `rg` when the tree has it, else `grep -rE`; both read hidden files and skip
`.git`. `edit(path, old, new)` replaces one verbatim occurrence, refuses any other count with the
count named, and keeps each line's own ending. Edits serialise on one lock.

A tree on this machine refuses a path that resolves outside it: `..`, an absolute path elsewhere, a
symlink out. A box's tree resolves it in the box (S14). `read` and `list_dir` go over the same tree.

### C4: The watch reports the change as the tree shows it; the model's own checks end the run _(enforced: mechanical)_ ^c4

- **Subject**: every turn of a run with the watch section, and every `criteria` declaration.
- **Violated when**: a settle or stable count reads anything but the diff, a test or scratch file
  starts the clock, a passing check set is stored, or a passing set fails to end the run.

Each turn the section reads the box's diff and sorts its files into tests, scratch and source; a
digest over the source change names it. The line says which source files the fix touches and since
which turn; tests and scratch start no clock. Past `notice_after` unchanged turns it asks for
`OUT{}` or a named gap; `settle_after` ends the run.

`criteria(cmds, timeout)` declares the acceptance checks: run once on the tree as it stands, refused
when all exit 0; a stored set reruns when the digest moves, and the run ends when all pass.
Declarations serialise on one lock, so a refused set cannot erase an accepted one.

### C5: A finish is accepted only after something ran against the change _(enforced: mechanical)_ ^c5

- **Subject**: every `OUT{}` of a run gated by the watch's `accept`.
- **Violated when**: a finish lands with no change, with tests or scratch alone, with the source
  changed in the same turn, with no `bash` or `python` result that ran in a later turn, or while a
  declared check fails.

`accept` reads the diff afresh and recomputes the digest over the sorted source paths the section
used. A digest the section has not seen is refused: a command in the same turn ran beside the edit
and saw the tree before it. Otherwise it needs one verifier RESULT, `bash` or `python`, that reached
its handler in a turn after the change; a refused or raising command ran nothing, a non-zero rc did
run. Each refusal says what to run next.

The gate reads that a command ran, never what it ran: a test the model edited itself and then ran
counts as verification (S5).

### C6: The box's diff is what comes back, and it lands on the person's tree only when asked _(enforced: mechanical)_ ^c6

- **Subject**: every diff read out of a box, and every chat over a remote box.
- **Violated when**: the diff carries stderr text or bytecode, a git error reads as no change, the
  patch reaches the directory without `--apply`, or a failing apply changes the directory.

`git_diff` reads the work tree against the base plus new files, never bytecode; stdout alone is the
patch and a wrong rc raises. A chat over a remote box pushes the files git sees to the same path and
commits a baseline there, so the patch reads against it.

At the end the patch is printed and saved beside the chat log; with `--apply` it is applied by `git
apply` from the repository root, whole or not at all, a failure said and the directory left. The
patch is read before the box is stopped; a box whose patch cannot be taken whole is kept until its
idle stop.

## Decisions

### D1: `hub/tools/box.py` and four boxes ^d1

Serves C1, C2 and C6. `Box`, `BoxBase`, `git_diff`, `inside` and `BoxTree` in `box.py`. The VM
(`shell.py`) is one container per conversation over the mounted directory. The docker box, named
`lion-` and eight hex characters, runs any image under `sleep infinity`. The Daytona box sends
stderr to a file behind a per-call marker and splits its one stream on it. It is replaced up to
three times when it never comes up; a box that dies later is named in `dead`, and the bench retries
once on a fresh box.

- **Landing evidence**: `tests/test_box.py` (the derived verbs, the timeout seam on both transports,
  no deadline reaching `exec` bare), `tests/test_shell.py` and `tests/test_daytona.py` (stubs; the
  real box under an opt-in flag, and a test that every real-box test is opt-in).

### D2: `hub/tools/code.py` and `fs.py` over a `Tree` ^d2

Serves C3. `code(actor, tree)` registers the three handlers and `files(actor, root)` the two
readers; the console passes a tree of its directory or of the box, the bench a tree of the box. The
tools do not know which. Both trees list a directory alike: every entry, hidden ones included,
sorted, `/` after a directory. An edit gives a new line the ending of the line before it, so mixed
endings stay mixed. A line ends in CRLF, else LF, else none if last; a bare CR is data.

- **Landing evidence**: `tests/test_code_tools.py` (fourteen: exactness, the single-file filename,
  the empty file, CRLF and mixed endings
  (`test_an_edit_reads_each_crlf_of_the_replacement_as_a_line_end`), bare CRs
  (`test_an_edit_leaves_a_bare_carriage_return_where_it_was`,
  `test_read_lines_shows_a_bare_carriage_return_as_text`,
  `test_an_edit_of_a_small_corpus_matches_the_read_and_changes_no_other_line`), hidden files, paths
  that leave the tree, the listing); `tests/test_daytona.py`, the box tree's listing;
  `tests/test_box.py`, symlinks out refused in both trees.

### D3: `hub/tools/watch.py`: `Watch`, `Criteria`, `criteria`, `accept` ^d3

Serves C4 and C5. The bench installs `watch.section`, `criteria` under a flag, `accept` as the job's
gate and the watch's `stop` as the stop rule, asked after the section has looked
([[ADR-0002-the-run#^c3|ADR-0002/C3]]); no console path installs it (S11). The state the section
keeps (source, since, stable, checks, passed) is written into the bench's row. The default
classifier calls a path a test under a `tests` directory, as a `conftest.py`, or by a `test_*` or
`*_test.py` name; no caller passes another.

- **Landing evidence**: `tests/test_watch.py` (the classifier, the notice then the stop, checks
  refused and rerun, the finish refused until a command ran, the racing declarations) and the solve
  test that lands an edit beside a refused finish.

### D4: Network on by default, `--offline` for host-only ^d4

Serves C2, on A4. A VM with no egress cannot install from the internet, and a console over a project
needs to; the person picks `--offline` when the directory holds what the internet must not see.

- **Landing evidence**: measured 2026-10-06 on container 1.4.1, whose `--internal` is host-only: no
  DNS, no egress and no answer from the LAN's router, while the host itself answered (S20). Opt-in:
  `test_an_offline_sandbox_has_no_dns_and_no_egress_and_still_reaches_the_host` in
  `tests/test_shell.py` probes both networks.

### D5: `hub/tools/runta.py`, a box under an egress policy ^d5

Serves C1 and C2. `RuntaSandbox` starts a runtime from a Runta image or checkpoint under an egress
policy the service enforces outside the guest; a box with a policy starts only one reporting it
(S16). The bench's launcher builds the image once (S18), finds it by name later (S19), and hands it
to `start`. `exec` keeps the remote box's timeout seam, files use the runtime's file API, and
`workdir` raises `SandboxDead` for an ended runtime. Its records come back as bus events and need
`capture` set.

- **Landing evidence**: `tests/test_runta.py` (the SDK and the HTTP client stubbed; the real service
  under an opt-in flag, listed in `tests/test_shell.py`'s opt-in test), among them
  `test_start_refuses_a_runtime_that_reports_another_policy_naming_both_and_deletes_it`,
  `test_resume_refuses_a_suspended_runtime_under_another_policy_before_it_runs_and_deletes_it`,
  `test_resume_refuses_a_runtime_that_comes_back_under_another_policy_and_deletes_it`,
  `test_resume_whose_sdk_call_fails_deletes_the_runtime_and_raises_that_error`,
  `test_a_run_past_a_fractional_deadline_is_timed_out_though_its_rounded_time_is_under_it`,
  `test_stop_closes_both_clients_when_one_fails_to_close_and_raises_the_first_error`,
  `test_a_failed_deletion_is_the_error_stop_raises_with_a_failed_client_close_attached`,
  `test_a_refused_start_whose_deletion_and_a_client_close_both_fail_names_the_deletion`,
  `test_a_close_that_is_cancelled_is_raised_not_noted_on_a_failed_deletion`,
  `test_close_errors_ride_a_cancelled_close_as_notes`,
  `test_find_image_asks_the_documented_maximum_once_and_finds_the_match_on_the_last_row`,
  `test_a_runtime_made_but_never_resolved_is_deleted_through_the_sdk_with_its_revision`,
  `test_a_poll_that_hangs_past_the_deadline_is_cut_there_and_the_build_times_out`,
  `test_a_request_that_keeps_arriving_is_ended_at_the_deadline_by_the_wall_clock`,
  `test_a_create_that_outlives_the_timeout_is_the_builds_timeout_and_no_poll_follows` and
  `test_a_runtime_that_ends_before_its_workdir_is_made_raises_sandbox_dead`.

## Alternatives

| approach                                            | rejected because                                                                              |
| --------------------------------------------------- | --------------------------------------------------------------------------------------------- |
| One box class with a backend switch                 | four transports differ in exec, files and liveness; a switch hides that                        |
| A VM per command                                    | 1.4 s per call and no state between calls; an exec into one VM is 60 ms                        |
| A host sandbox profile                              | a deprecated, undocumented profile language, and the host's kernel and tools exposed           |
| `bash` with `sed` and heredocs only                 | a shell line per look, and heredoc edits fought the model's tool-call training                 |
| Line-number edits                                   | numbers drift after the first edit in a file; a verbatim `old` does not                        |
| Trusting `OUT{}` once the diff is non-empty         | on the bench: four turns, no test, wrong                                                       |
| Requiring the tests the issue names                 | the model does not always know them; a command run is what it can always do                    |
| A turn hook instead of a section                    | a hook's line cannot gate `OUT{}`; the gate needs the digest the section keeps                 |
| Applying the box's patch by default                 | the patch is the person's to land; a partial apply leaves a tree nobody chose                 |

## Consequences

- **S1**: The model's tests run on Linux; a host-only behaviour is not seen from the console.
- **S2**: The `/opt` volume persists across conversations, so a second chat's environment sync is
  fast and a broken one is cleared by removing the volume. A chat that dies without `stop` leaves a
  VM named after the chat; a leaked remote box stops after sixty idle minutes and is then deleted.
- **S3**: A bench run on these tools measures these tools: a change to `code` or `shell` moves the
  bench number ([[ADR-0012-the-bench|ADR-0012]], the bench).
- **S4**: `search` in an image without `rg` falls back to `grep -rE`, which reads no ignore files;
  the evaluation images are such.
- **S5**: A model that edits and finishes in one turn pays one more turn, and the refusal says why.
  The gate cannot tell a test the model edited from one it did not; naming the edited test in the
  refusal is the next candidate if that shape repeats.
- **S6**: The box itself reads and writes anywhere; only the model's tools are bound to the tree.
  The bench's grader writes its patch through the box. The remote box passes each call's stderr and
  any stdin, and the push's archive, through files under its own `/tmp`.
- **S7**: The evaluation image's prelude activates one environment for the model's `bash` and the
  grader's `run`, so both see the same tree state; a timed-out `run` reads 124 where `exec` reads
  137.
- **S8**: The boundary: an executor over content-addressed trees with declared write paths and
  receipts is the kernel's. A box here is a process the model's commands run in apart from this
  machine, its patch the only thing that comes back, and nothing here is a receipt. Two sandboxes
  with receipts neither can see is the fork the kernel's port closes, not this record.
- **S9**: The gate answers neither of two other miss shapes: a finish it accepts whose fix the
  grader passes only in part, and a run that reaches its time budget with no accepted finish. Both
  occur in the two unaided loop bench runs on these tools ([[ADR-0012-the-bench#^c5|ADR-0012/C5]]),
  where 15 and 18 of 29 misses ended at the time budget.
- **S10**: The VM's image, `lion-sandbox`, is built from `hub/tools/sandbox/Dockerfile` when a chat
  starts the VM without it; a failed build ends the chat with the build's tail. It is
  `python:3.12-slim` with git, ripgrep, jq, curl and `uv`, whose project environment is `/opt/venv`
  on the `/opt` volume, never the directory's own `.venv`.
- **S11**: No console path installs the watch. A chat over its own directory whose hooks carry the
  `tree-changed` turn hook ([[ADR-0005-command-handling|ADR-0005]] S4) hears the files changed since
  the last turn and a moved HEAD; in a boxed chat that hook reads this machine's tree, which the
  model's tools do not change.
- **S12**: The derived `read` carries a file out of the box as base64. `git_diff` lists the new
  files NUL-separated, so a name git would quote reaches the diff as it is; no test pins such a
  name.
- **S13**: The VM box's `exec`, and the `run` derived from it, take a timeout in seconds only: a
  missing one fails while the in-VM `timeout` guard is formatted, before any command runs, where the
  docker and remote boxes run with no deadline. `tests/test_box.py` pins both:
  `test_the_vm_box_refuses_a_missing_deadline_before_any_command_runs` and
  `test_no_deadline_reaches_exec_bare_never_as_a_large_number`. One caller passes none, where this
  row once said no caller did: the bench's codex arm at a time budget of 0
  (`bench/swe/codex_cli.py`, `test_time_budget_zero_means_no_deadline` in
  `tests/test_swe_codex_cli.py`).
- **S14**: The box tree's bound read the path's text only, so a symlink inside `workdir` pointing
  elsewhere in the box was read and written through. `BoxTree` now resolves the path in the box, as
  written and as normalised, and refuses either outside `workdir`. The resolver keeps every byte of
  a name, a newline it ends with included, so a link into a sibling named as the tree plus a newline
  is refused; its answer is three NUL-ended paths and nothing else. Pinned against `LocalTree`:
  `test_the_box_tree_resolves_a_symlink_in_the_box_before_its_bound`,
  `test_a_resolver_answer_that_is_not_three_nul_ended_paths_is_refused`.
- **S15**: A process the model runs in the box reads anywhere already (S6), so the tree's bound is
  no boundary against one: a link it swaps between the resolve and the read reaches what that
  process could read itself.
- **S16**: A box sends its policy with the create, starts only a runtime reporting it, and with none
  sends and checks none. A resume reads the policy first, so a mismatch is deleted unwoken, then
  again (S17). A runtime that reports another policy, cannot be read, or fails to resume is deleted,
  raising `SandboxDead` naming both policies, else the error, and any failed deletion. `stop()`
  tries both clients and the deletion, raising a cancellation, else a failed deletion, else the
  first close error, the rest riding it as notes.
- **S17**: A policy set on a running runtime, as after a restore, leaves its processes a window
  under the old one, and the change can read back before it holds. A resume that changes the policy
  itself is caught only by the read after it. A closure that matters is proven from inside the box.
- **S18**: An image build is awaited to its timeout, counted from before the create request. Each
  request ends at it at the latest, by wall clock, as does each 15 s wait, and a failed request is
  retried only while time is left. The build is reported timed out at the deadline plus scheduling
  latency, and a build that succeeded is reported as such; decoding a response that arrived in time
  is outside the bound. Two concurrent first builds may both build.
- **S19**: The service lists at most 100 builds per request, with no cursor. The lookup sorts the
  page it returns by `updated_at`, read as instants, and reuses the newest matching build; a row
  whose time is missing, malformed or without an offset sorts oldest. A matching build the page
  omits is not found and the image is built again
  (`test_find_image_does_not_find_a_build_the_page_leaves_out`,
  `test_find_image_orders_builds_by_the_instant_and_a_row_without_one_is_the_oldest`).
- **S20**: Either network reaches the host. A service it serves on all its addresses answered the VM
  at the network's gateway and at the host's LAN address, on both networks, 2026-10-06; on the
  host-only one, a service bound to loopback did not. C2 bounds the host paths a command touches,
  not the host's services, so `--offline` cuts the VM's own way to the internet, not its way to what
  the host serves.
- **S21**: The host-only network is one named `lion-offline`, made with `--internal` when missing.
  The start reads its mode back from the CLI and refuses one that is not host-only, attaching none:
  a network of that name made another way would give the VM its egress.
