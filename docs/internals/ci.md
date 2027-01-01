# CI reliability

`scripts/ci.sh` is the entry point for current Python checks in CI, local
development, and pre-commit. Workflows select a command and set policy through
environment variables.
The main CI and release test matrices run pytest through it. Other steps
call pytest directly, among them the documentation contract tests in CI and in
the docs deploy, the serial performance tests and the `lionagi.runtime` jobs.

## Release

The Release workflow resolves the published `v<version>` release to a full commit
SHA. The tag must match the source package's version and the event's commit. The
test matrix runs `scripts/ci.sh test-python` at that tag on Python 3.11 through
3.14, with the same selection as CI's non-coverage lane, and the wheel is built
from the same SHA after every leg has passed. A failed upload leaves the run red;
rerun the release-event run to try the upload again.

Releases of the 1.x line are made from the `release/1.x` branch, whose own Release
workflow also publishes the Studio container image. GitHub starts scheduled
workflows from the default branch only, so one workflow that serves 1.x is kept
here: `image-matches-pypi.yml`.

## Test lanes

Pull requests into `main` run the full Python 3.11–3.14 set. Other pull
requests run Python 3.11 and 3.14. The full set also runs on pushes to `main` and
`develop`, so a failure exclusive to 3.12 or 3.13 in a pull request into another
branch shows on the pull request that takes that branch into `main`.
Manual runs of the required workflow can request 3.11 and 3.14 only.
Python 3.11 carries coverage on pushes and manual runs, never on pull requests.

The required marker expression is:

```text
not performance and not flaky_quarantine
```

CI runs every failure on non-coverage legs (`MAXFAIL=0`). The coverage leg uses
a catastrophic-failure ceiling of 25 because it is the critical path. Local
commands retain the faster defaults of 3 and 1. The Python runner (`scripts/ci.sh`)
defaults `MAX_WORKER_RESTART` to 4 in all three test commands; CI does not override it.
Worker crashes still identify the owning test. The JUnit census rejects missing
collected test IDs after an early stop, and the test-step and job timeouts in
`.github/workflows/ci.yml` bound a controller stalled on worker replacement.

`performance` tests run serially in `ci.yml`'s advisory `performance` job,
outside the required matrix. Tests marked `slow_timing` exercise real deadline
behavior and must have at least 10x scheduling margin. There are no blanket
test retries.

The separate `quarantine` job runs only `flaky_quarantine` tests on Python 3.12.
It is `continue-on-error` and intentionally absent from `ci-gate`; its result is
visible but cannot block a merge. `performance` is not among
`ci-gate`'s needs either. `ci-gate` is fail-closed for every job it needs: each
hard gate must succeed, and the two path-filtered gates (`minimal-import` and
`runtime`) may skip only when the `changes` job succeeded and reported their
inputs unchanged.

## Quarantine lifecycle

`tests/quarantine.txt` is the source of truth. Each non-comment line is:

```text
YYYY-MM-DD | exact pytest nodeid | first assertion or exception signature
```

Collection applies the marker from the manifest, so source tests do not carry
stale quarantine annotations. The lint job validates the manifest and fails
above 15 entries, naming the oldest entries.

A test enters only after two independent false failures with the same signature.
Before adding it, retain the failure artifacts and confirm the failures came
from separate run IDs. Quarantine is containment, not a substitute for a root
cause investigation.

A test exits after its root-cause fix lands and its quarantine step is green for
50 consecutive workflow runs. In the Actions history, inspect the `Run
quarantined tests only` step rather than the overall continue-on-error job. This
command lists the run IDs used for that review:

```bash
gh run list --workflow ci.yml --limit 50 --json databaseId,createdAt,headSha
```

Use `gh run view RUN_ID --json jobs` to verify that step's conclusion for every
run. Remove the manifest line only after all 50 are `success`; the next required
run proves the test has rejoined the blocking lane.

## Failure telemetry

Every failed test leg uploads `failures.jsonl`. Each record contains the exact
nodeid, Python matrix leg, first failure signature, run ID, and attempt. Generate
a windowed report from downloaded artifact directories:

```bash
uv run python scripts/flake_report.py path/to/downloaded-artifacts/
```

Or let the report list and download matching artifacts from LionAGI's GitHub
repository using run-list JSON:

```bash
set -o pipefail
gh run list --repo github.com/ohdearquant/lionagi --workflow ci.yml --limit 60 --json databaseId,status,conclusion \
  | uv run python scripts/flake_report.py --gh-runs -
```

The report separates failure occurrences from distinct run IDs, lists every
signature with its own run count, and labels each nodeid as quarantined or new.
GitHub mode also reports the number of distinct requested runs, completely
read runs, read artifacts, and distinct failed tests. A run can count as read
only if its status is `completed` and its conclusion is `success` or `failure`.
For those runs, a successful listing with no matching artifacts is sufficient.
This only describes what GitHub still lists, since previously purged artifacts
are absent from the inventory.

An incomplete outcome, including cancelled, still running, or missing status
or conclusion, marks the run incomplete even if artifacts are readable. An
incomplete listing or an expired, missing, or unreadable matching artifact also
makes the report incomplete. The report keeps rows from readable artifacts and
exits 3. Invalid run-list input, including duplicate IDs with conflicting
outcomes, argument errors, and failed local input reads exit 2. A complete
report, including an observed empty window, exits 0.
The peak-RSS report remains the companion diagnostic for hard worker crashes.

## Timeouts and distribution

The per-test timeout is 300 seconds. Pytest's faulthandler dumps every thread at
270 seconds, before pytest-timeout's thread-method termination. Lowering the
test timeout requires a full non-performance duration run and at least 3x
headroom over its slowest legitimate test.

The required lane retains `--dist loadfile`. Some test files mutate process
environment and module state, so file affinity is part of isolation. Duration
data should be reviewed for stragglers before proposing `loadgroup`; a change
also requires explicit `xdist_group` markers for every state-leaking file.

## Homes of the suite's own

`tests/conftest.py` points `HOME`, `LIONAGI_HOME` and `CODEX_HOME` into one new temporary
directory, whatever they said before, and removes it when the process ends. Settings, plugins,
MCP servers and Codex profiles are looked up through them, so a run that kept the developer's would
read the developer's files and could write beside them. The processes a test starts inherit the
replacement.

This comes before any import, since `lionagi._paths` reads `LIONAGI_HOME` once, when it is imported.
If lionagi is already imported by then, the suite stops with an error.

A lookup that walks up from the working directory leaves out the `.lionagi` of the account's own
home, read from the password database (ADR-0088 Amendment 1). A checkout below that home therefore
does not find it either. Where there is no such entry, nothing is left out.

Keys are read from the environment and from dotenv files. The conftest empties the list of dotenv
files of the suite's settings, so a key in a developer's `.env` is no key of the suite's.
`tests/test_home_dotenv.py` writes a `.env` of its own and removes it afterwards.

`tests/test_suite_setup.py` starts a second pytest with homes of a caller and checks that they are
neither used nor written to.

To keep a run outside the suite apart from the account's settings, point `HOME` and `LIONAGI_HOME`
into a scratch directory.
