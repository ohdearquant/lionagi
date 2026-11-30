#!/usr/bin/env bash
set -euo pipefail

# ci.sh — Single source of truth for CI checks.
# Used by: Makefile, .github/workflows/ci.yml, pre-commit hooks.
# Usage: scripts/ci.sh <command> [args...]

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
FRONTEND_DIR="$REPO_ROOT/apps/studio/frontend"
MARKETPLACE_DIR="$REPO_ROOT/marketplace"
NOTEBOOK_HYGIENE_SCRIPT="$REPO_ROOT/scripts/lint_notebook_hygiene.py"
QUARANTINE_SCRIPT="$REPO_ROOT/scripts/quarantine.py"
PY_HYGIENE_SCRIPT="$REPO_ROOT/scripts/lint_python_hygiene.py"
COVERAGE_CHECK_SCRIPT="$REPO_ROOT/scripts/check_suite_coverage.py"
TEST_ROOTS_SCRIPT="$REPO_ROOT/scripts/test_roots.py"
TEST_SHARDS_SCRIPT="$REPO_ROOT/scripts/test_shards.py"

_has_cmd() { command -v "$1" &>/dev/null; }

_require() {
  for cmd in "$@"; do
    _has_cmd "$cmd" || { echo "SKIP: $cmd not found"; return 1; }
  done
}

# ---------------------------------------------------------------------------
# Python
# ---------------------------------------------------------------------------

# A pytest run can end before it reaches every collected test and still print a
# summary that reads like a whole suite: at a restart limit of 0 a crashed xdist
# worker takes the whole session down with it, and --maxfail stops the session
# at its cap. Neither says how much was left unrun, so every lane below writes a
# JUnit report and refuses when any collected test ID has no result.
_junit_report_path() {
  if [ -n "${PYTEST_JUNIT_XML:-}" ]; then
    mkdir -p "$(dirname "$PYTEST_JUNIT_XML")"
    echo "$PYTEST_JUNIT_XML"
  else
    mktemp "${TMPDIR:-/tmp}/ci-junit-XXXXXX"
  fi
}

_discard_temporary_junit() {
  [ "$1" = "${PYTEST_JUNIT_XML:-}" ] || rm -f "$1"
}

_check_suite_coverage() {
  local junit="$1" markexpr="$2"
  shift 2
  # `--` because a shard's targets carry --ignore options, which the check
  # passes on to pytest rather than reading as its own.
  uv run python "$COVERAGE_CHECK_SCRIPT" --junit "$junit" -m "$markexpr" -- "$@"
}

# The default targets of a suite lane, appended to the caller's `targets`: the
# configured test roots, or with a shard name the arguments test_shards.py
# gives for that shard. Both print paths relative to the repository, one per
# line; a shard's --ignore lines are rewritten to absolute paths like the rest.
_append_default_targets() {
  local lines line
  if [ $# -eq 0 ]; then
    lines=$(uv run python "$TEST_ROOTS_SCRIPT") || return 1
  else
    lines=$(uv run python "$TEST_SHARDS_SCRIPT" "$1") || return 1
  fi
  while IFS= read -r line; do
    case "$line" in
      --ignore=*) targets+=("--ignore=$REPO_ROOT/${line#--ignore=}") ;;
      *) targets+=("$REPO_ROOT/$line") ;;
    esac
  done <<< "$lines"
}

# `--shard NAME` in place of targets runs one CI shard of the suite.
_shard_name() {
  if [ "${1:-}" = "--shard" ]; then
    if [ $# -ne 2 ] || [ -z "$2" ]; then
      echo "--shard takes one shard name and no other targets" >&2
      return 2
    fi
    echo "$2"
  fi
}

lint-python() {
  # One list for both steps, or a directory added later reaches one of them and
  # is silently left out of the other.
  local paths=("$@")
  if [ $# -eq 0 ]; then
    paths=(lionagi/ lionhub/ apps/ tests/ marketplace/ scripts/)
  fi
  echo "==> ruff check"
  uv run ruff check "${paths[@]}"
  # --check, never the writing form: fmt-python is where formatting is applied.
  # Without this a file can sit unformatted on main indefinitely, since the
  # pre-commit hook only ever sees files someone is committing.
  echo "==> ruff format --check"
  uv run ruff format --check "${paths[@]}"
}

lint-quarantine() {
  echo "==> pytest quarantine manifest"
  uv run python "$QUARANTINE_SCRIPT" check --max-entries 15
}

lint-data-files() {
  echo "==> changed data files"
  uv run --no-sync python "$REPO_ROOT/scripts/check_data_files.py" "$@"
}

fmt-python() {
  echo "==> ruff format"
  uv run ruff format "${@:-.}"
  echo "==> ruff check --fix"
  uv run ruff check --fix "${@:-.}" 2>/dev/null || true
}

# Wall-clock perf/scaling tests are unreliable under CI load + coverage; they
# are gated behind the `performance` marker and run by ci.yml's dedicated lane.
# Override with PYTEST_MARKEXPR=performance (or "") to run them locally.
test-python() {
  echo "==> pytest"
  # --max-worker-restart: a crashed xdist worker still prints "crashed while
  # running <nodeid>" whatever this limit is, but at 0 xdist shuts every other
  # worker down with it, and the run then ends wherever it had got to while its
  # summary counts still read like a whole suite, with thousands of collected
  # tests left unrun; at 4 xdist may retry crashed workers, but the run can
  # still stop with tests missing after its restart limit is exhausted.
  # The risk it buys is the one this was 0 for -- a replacement that is never
  # scheduled leaves the controller blocked with no test name -- seen on small
  # target sets and on the full suite, where the job's timeout in ci.yml ends
  # it; MAX_WORKER_RESTART=0 is the way back for a job that hits it. The coverage check below is what makes an
  # early end loud either way by checking distinct test IDs.
  local markexpr="${PYTEST_MARKEXPR:-not performance and not flaky_quarantine}"
  local targets=("$@") shard
  shard=$(_shard_name "$@") || return $?
  [ -z "$shard" ] || targets=()
  if [ ${#targets[@]} -eq 0 ]; then
    local UV_PROJECT="$REPO_ROOT"
    export UV_PROJECT
    _append_default_targets ${shard:+"$shard"} || return 1
  fi
  local junit
  junit="$(_junit_report_path)"
  local rc=0
  uv run pytest \
    --maxfail="${MAXFAIL:-3}" \
    --max-worker-restart="${MAX_WORKER_RESTART:-4}" \
    -m "$markexpr" \
    --disable-warnings \
    -o junit_family=legacy --junitxml="$junit" \
    "${targets[@]}" || rc=$?
  _check_suite_coverage "$junit" "$markexpr" "${targets[@]}" || rc=1
  _discard_temporary_junit "$junit"
  return $rc
}

test-python-cov() {
  echo "==> pytest with coverage"
  # --max-worker-restart and the coverage check: see test-python.
  local markexpr="${PYTEST_MARKEXPR:-not performance and not flaky_quarantine}"
  local targets=("$@") shard
  shard=$(_shard_name "$@") || return $?
  [ -z "$shard" ] || targets=()
  if [ ${#targets[@]} -eq 0 ]; then
    local UV_PROJECT="$REPO_ROOT"
    export UV_PROJECT
    _append_default_targets ${shard:+"$shard"} || return 1
  fi
  local junit
  junit="$(_junit_report_path)"
  local rc=0
  uv run pytest \
    --maxfail="${MAXFAIL:-1}" \
    --max-worker-restart="${MAX_WORKER_RESTART:-4}" \
    -m "$markexpr" \
    --disable-warnings \
    --cov=lionagi --cov=lionhub --cov-report=xml --cov-report=term \
    -o junit_family=legacy --junitxml="$junit" \
    "${targets[@]}" || rc=$?
  _check_suite_coverage "$junit" "$markexpr" "${targets[@]}" || rc=1
  _discard_temporary_junit "$junit"
  return $rc
}

test-python-quarantine() {
  echo "==> quarantined pytest lane"
  local UV_PROJECT="$REPO_ROOT" roots root
  export UV_PROJECT
  local quarantine_count
  quarantine_count=$(uv run python "$QUARANTINE_SCRIPT" count)
  if [ "$quarantine_count" -eq 0 ]; then
    echo "No quarantined tests; lane is green."
    return 0
  fi

  # --max-worker-restart and the coverage check: see test-python.
  roots=$(uv run python "$TEST_ROOTS_SCRIPT") || return 1
  local targets=()
  while IFS= read -r root; do targets+=("$REPO_ROOT/$root"); done <<< "$roots"
  local junit
  junit="$(_junit_report_path)"
  local rc=0
  uv run pytest \
    --maxfail="${MAXFAIL:-0}" \
    --max-worker-restart="${MAX_WORKER_RESTART:-4}" \
    -m flaky_quarantine \
    --disable-warnings \
    -o junit_family=legacy --junitxml="$junit" \
    "${targets[@]}" || rc=$?
  _check_suite_coverage "$junit" "flaky_quarantine" "${targets[@]}" || rc=1
  _discard_temporary_junit "$junit"
  return $rc
}

# ---------------------------------------------------------------------------
# Frontend (apps/studio/frontend)
# ---------------------------------------------------------------------------

_fe_ready() {
  [ -d "$FRONTEND_DIR/node_modules" ] || {
    echo "SKIP: frontend node_modules missing (run 'make fe-install' first)"
    return 1
  }
}

fe-install() {
  echo "==> pnpm install (frontend)"
  cd "$FRONTEND_DIR"
  if _has_cmd pnpm; then
    pnpm install --frozen-lockfile 2>/dev/null || pnpm install
  elif _has_cmd npm; then
    npm ci 2>/dev/null || npm install
  else
    echo "SKIP: no pnpm or npm"; return 1
  fi
}

lint-frontend() {
  _fe_ready || return 0
  cd "$FRONTEND_DIR"
  echo "==> eslint"
  npx eslint .
  echo "==> tsc --noEmit"
  npx tsc --noEmit
}

fmt-frontend() {
  _fe_ready || return 0
  cd "$FRONTEND_DIR"
  echo "==> prettier --write"
  npx prettier --write .
}

fmt-check-frontend() {
  _fe_ready || return 0
  cd "$FRONTEND_DIR"
  echo "==> prettier --check"
  npx prettier --check .
}

build-frontend() {
  _fe_ready || return 0
  cd "$FRONTEND_DIR"
  echo "==> next build"
  npx next build
}

typecheck-frontend() {
  _fe_ready || return 0
  cd "$FRONTEND_DIR"
  echo "==> tsc --noEmit"
  npx tsc --noEmit
}

# ---------------------------------------------------------------------------
# Marketplace
# ---------------------------------------------------------------------------

lint-marketplace() {
  echo "==> marketplace content lint"
  cd "$REPO_ROOT"
  local rc=0
  local SCAN_PATHS="marketplace/ .claude-plugin/ README.md"

  echo "  checking absolute paths..."
  if rg --hidden "/Users/lion" $SCAN_PATHS 2>/dev/null; then
    echo "  FAIL: absolute paths found"; rc=1
  fi

  echo "  checking stale repo refs..."
  if rg --hidden "khive-ai/lionagi" $SCAN_PATHS 2>/dev/null; then
    echo "  FAIL: stale khive-ai/lionagi refs found"; rc=1
  fi

  echo "  checking yolo without bypass..."
  # Multiline-aware: join backslash-continued lines before checking
  # for --yolo without --bypass.
  if _has_cmd python3 || _has_cmd python; then
    local py=$(_has_cmd python3 && echo python3 || echo python)
    local yolo_files
    yolo_files=$(rg -l --hidden 'li play' $SCAN_PATHS 2>/dev/null || true)
    if [ -n "$yolo_files" ]; then
      if ! echo "$yolo_files" | xargs "$py" -c "
import sys, re
rc = 0
for path in sys.argv[1:]:
    text = open(path).read()
    joined = re.sub(r'\\\\\n\s*', ' ', text)
    for m in re.finditer(r'li play[^\n]*--yolo[^\n]*', joined):
        if '--bypass' not in m.group():
            print(f'{path}: {m.group().strip()[:120]}')
            rc = 1
sys.exit(rc)
"; then
        echo "  FAIL: --yolo without --bypass found"; rc=1
      fi
    fi
  else
    if rg --hidden 'li play.*--yolo' $SCAN_PATHS 2>/dev/null | grep -v -- '--bypass' | grep -q .; then
      echo "  FAIL: --yolo without --bypass found"; rc=1
    fi
  fi

  echo "  validating manifests..."
  if _has_cmd python3; then
    python3 "$MARKETPLACE_DIR/scripts/validate_manifests.py" || rc=1
  elif _has_cmd python; then
    python "$MARKETPLACE_DIR/scripts/validate_manifests.py" || rc=1
  else
    echo "  SKIP: no python for manifest validation"
  fi

  echo "  linting skill content..."
  if _has_cmd uv; then
    uv run python "$MARKETPLACE_DIR/scripts/lint_skills.py" || rc=1
  elif _has_cmd python3; then
    python3 "$MARKETPLACE_DIR/scripts/lint_skills.py" || rc=1
  elif _has_cmd python; then
    python "$MARKETPLACE_DIR/scripts/lint_skills.py" || rc=1
  else
    echo "  SKIP: no python for skill content lint"
  fi

  echo "  running pytest-based surface validation..."
  if _has_cmd uv; then
    uv run pytest tests/marketplace_lint.py -v --timeout=60 --no-header -q || rc=1
  elif [ "${GITHUB_ACTIONS:-}" = true ]; then
    # A CI job that reports this lint must have run it.
    echo "  FAIL: uv not found, so pytest marketplace validation did not run"
    rc=1
  else
    echo "  SKIP: uv not found for pytest marketplace validation"
  fi

  [ $rc -eq 0 ] && echo "  marketplace lint: PASS" || { echo "  marketplace lint: FAIL"; return 1; }
}

# ---------------------------------------------------------------------------
# Publication hygiene (docs/, docs/_archive/, notebooks/, cookbooks/, repo root)
#
# lint-marketplace's absolute-path check above only covers marketplace/ +
# .claude-plugin/ + README.md. This check covers the rest of the tree that
# can carry publication leaks: archived ADRs, notebooks, cookbooks, and stray files
# dropped at the repo root (e.g. internal review scratch files).
# ---------------------------------------------------------------------------

_hygiene_rg_scan() {
  local rg_bin="$1"
  local label="$2"
  shift 2

  local rg_rc=0
  if "$rg_bin" "$@"; then
    echo "  FAIL: $label found"
    return 1
  else
    rg_rc=$?
  fi

  if [ "$rg_rc" -eq 1 ]; then
    return 0
  fi

  echo "  scanner error: ripgrep failed while checking $label (exit $rg_rc)" >&2
  return 2
}

# Same contract as _hygiene_rg_scan (0=pass, 1=match found, 2=scanner error).
# Public credits are allowlisted only as complete, known lines; sharing a line
# with a public name must not hide separate process narration. Of the remaining
# mentions, the possessive form ("Ocean's <anything>") is always narration and
# stays a catch-all; bare-name mentions are narrowed to actor/action,
# role-level, and passive-attribution forms so geographic or common-noun uses
# do not fire.
_hygiene_founder_name_scan() {
  local rg_bin="$1"
  local label="$2"
  shift 2

  local output
  local rg_rc=0
  output="$("$rg_bin" -n "$@" 2>&1)" || rg_rc=$?

  if [ "$rg_rc" -gt 1 ]; then
    printf '%s\n' "$output" >&2
    echo "  scanner error: ripgrep failed while checking $label (exit $rg_rc)" >&2
    return 2
  fi

  local public_credit_re
  public_credit_re='^[^:]+:[0-9]+:(lionagi: author Haiyang \(Ocean\) Li|Author: Haiyang Li - Ocean|copyright: Copyright &copy; 2024-2026 Ocean Li and LionAGI Contributors)$'
  local process_re
  process_re="(^|[^[:alnum:]_])Ocean's([^[:alnum:]_]|$)|(^|[^[:alnum:]_])Ocean([[:space:]]+(approved|confirmed|said|says|wants|wanted|decided|directed|reviewed|requested|instructed|asked|agreed|rejected|preferred|mandated)|-level)([^[:alnum:]_]|$)|(^|[^[:alnum:]_])(approved|confirmed|directed|reviewed|requested|instructed)([[:space:]]+[[:alnum:]_-]+){0,3}[[:space:]]+by[[:space:]]+Ocean([^[:alnum:]_]|$)"

  local leaked
  leaked="$(printf '%s\n' "$output" | grep -vE "$public_credit_re" | grep -E "$process_re" || true)"
  if [ -n "$leaked" ]; then
    printf '%s\n' "$leaked"
    echo "  FAIL: $label found"
    return 1
  fi
  return 0
}

lint-hygiene() {
  echo "==> publication hygiene lint (docs/notebooks/cookbooks/root + python source trees)"
  cd "$REPO_ROOT"
  local rc=0
  local scan_rc=0
  local rg_bin="${RG_BIN:-rg}"
  if ! _has_cmd "$rg_bin"; then
    echo "ERROR: ripgrep (rg) is required for publication hygiene. Install ripgrep and retry." >&2
    return 2
  fi

  # docs/ is scanned recursively, so docs/_archive/ (nested under it) is
  # covered by the same pass. Repo root is scanned at depth 1 only (its own
  # files), so this never descends into src/tests/benchmarks trees where
  # "lambda:" is overwhelmingly Python's own closure syntax. lion1/ is a
  # subproject with its own docs and notebooks; the "lambda:" pass below skips
  # *.py, so its source is read by the Python scanner instead.
  local CONTENT_PATHS=(docs/ notebooks/ cookbooks/ lion1/)

  echo "  checking absolute machine-local paths..."
  # Scanned across ALL file types, including .py — a hardcoded machine path
  # in a committed Python helper (e.g. a notebook script) is exactly
  # as much of a leak as one in markdown; the .py exclusion below is scoped
  # to the lambda namespace check only, where it guards against
  # Python's own closure syntax, not this check.
  if _hygiene_rg_scan "$rg_bin" "machine-local paths" --hidden '/Users/[^/[:space:]"]+/' "${CONTENT_PATHS[@]}"; then
    :
  else
    scan_rc=$?
    if [ "$scan_rc" -gt "$rc" ]; then rc=$scan_rc; fi
  fi
  if _hygiene_rg_scan "$rg_bin" "machine-local paths at repo root" --hidden --max-depth 1 -g '!.git' '/Users/[^/[:space:]"]+/' .; then
    :
  else
    scan_rc=$?
    if [ "$scan_rc" -gt "$rc" ]; then rc=$scan_rc; fi
  fi

  echo "  checking internal namespace identifiers (lambda:<name>)..."
  # .py/.ipynb are excluded from this textual pass and parsed separately
  # (below) so valid Python lambda expressions in actual code are never
  # mistaken for namespace identifiers.
  if _hygiene_rg_scan "$rg_bin" "internal namespace identifiers" --hidden -g '!*.py' -g '!*.ipynb' '\blambda:[a-z][a-z0-9_-]*\b' "${CONTENT_PATHS[@]}"; then
    :
  else
    scan_rc=$?
    if [ "$scan_rc" -gt "$rc" ]; then rc=$scan_rc; fi
  fi
  if _hygiene_rg_scan "$rg_bin" "internal namespace identifiers at repo root" --hidden --max-depth 1 -g '!*.py' -g '!*.ipynb' -g '!.git' '\blambda:[a-z][a-z0-9_-]*\b' .; then
    :
  else
    scan_rc=$?
    if [ "$scan_rc" -gt "$rc" ]; then rc=$scan_rc; fi
  fi
  # Source trees are included here and nowhere else in this function. The rg
  # pass above has to skip *.py wholesale, because Python's own zero-argument
  # `lambda:` closure syntax is indistinguishable from a leaked identifier to a
  # line-oriented matcher. This scanner tokenizes, so it inspects comments,
  # docstrings and string literals only and never sees closure syntax at all --
  # which is exactly what makes the source trees safe to scan and what the
  # narrower scope was leaving unscanned.
  if uv run python "$PY_HYGIENE_SCRIPT" \
    docs/ notebooks/ cookbooks/ examples/ lionagi/ lionhub/ tests/ scripts/ benchmarks/ marketplace/ lion1/ apps/ .github/; then
    :
  else
    scan_rc=$?
    if [ "$scan_rc" -eq 1 ]; then
      echo "  FAIL: internal namespace identifiers found in Python comments/strings"
    else
      echo "  scanner error: python hygiene scan failed (exit $scan_rc)" >&2
    fi
    if [ "$scan_rc" -gt "$rc" ]; then rc=$scan_rc; fi
  fi
  if uv run python "$NOTEBOOK_HYGIENE_SCRIPT" notebooks/ cookbooks/ lion1/; then
    :
  else
    scan_rc=$?
    if [ "$scan_rc" -eq 1 ]; then
      echo "  FAIL: internal namespace identifiers found in notebook prose or outputs"
    else
      echo "  scanner error: notebook hygiene scan failed (exit $scan_rc)" >&2
    fi
    if [ "$scan_rc" -gt "$rc" ]; then rc=$scan_rc; fi
  fi

  # The Unicode shorthand cannot be Python's lambda keyword, so source files
  # do not need the code-cell exclusion used above.
  if _hygiene_rg_scan "$rg_bin" "internal Unicode namespace identifiers" --hidden 'λ:[a-z][a-z0-9_-]*' "${CONTENT_PATHS[@]}"; then
    :
  else
    scan_rc=$?
    if [ "$scan_rc" -gt "$rc" ]; then rc=$scan_rc; fi
  fi
  if _hygiene_rg_scan "$rg_bin" "internal Unicode namespace identifiers at repo root" --hidden --max-depth 1 -g '!.git' 'λ:[a-z][a-z0-9_-]*' .; then
    :
  else
    scan_rc=$?
    if [ "$scan_rc" -gt "$rc" ]; then rc=$scan_rc; fi
  fi

  echo "  checking founder-name process narration (Ocean / Ocean's)..."
  if _hygiene_founder_name_scan "$rg_bin" "founder-name process narration" --hidden "\bOcean('s)?\b" "${CONTENT_PATHS[@]}"; then
    :
  else
    scan_rc=$?
    if [ "$scan_rc" -gt "$rc" ]; then rc=$scan_rc; fi
  fi
  if _hygiene_founder_name_scan "$rg_bin" "founder-name process narration at repo root" --hidden --max-depth 1 -g '!.git' "\bOcean('s)?\b" .; then
    :
  else
    scan_rc=$?
    if [ "$scan_rc" -gt "$rc" ]; then rc=$scan_rc; fi
  fi

  if [ "$rc" -eq 0 ]; then
    echo "  publication hygiene: PASS"
  elif [ "$rc" -eq 1 ]; then
    echo "  publication hygiene: FAIL"
    return 1
  else
    echo "  publication hygiene: ERROR" >&2
    return "$rc"
  fi
}

# ---------------------------------------------------------------------------
# Composite
# ---------------------------------------------------------------------------

lint() {
  lint-python "$@"
  lint-quarantine
  lint-data-files
  lint-frontend
  lint-marketplace
  lint-hygiene
}

fmt() {
  fmt-python "$@"
  fmt-frontend
}

ci() {
  echo "=== CI: lint ==="
  lint-python
  lint-quarantine
  lint-data-files
  lint-frontend
  lint-marketplace
  lint-hygiene

  echo ""
  echo "=== CI: test ==="
  test-python

  echo ""
  echo "=== CI: build ==="
  build-frontend

  echo ""
  echo "ALL CI CHECKS PASSED"
}

# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

cmd="${1:-help}"
shift 2>/dev/null || true

case "$cmd" in
  lint-python|lint-quarantine|lint-data-files|fmt-python|test-python|test-python-cov|test-python-quarantine) "$cmd" "$@" ;;
  lint-frontend|fmt-frontend|fmt-check-frontend|build-frontend|typecheck-frontend|fe-install) "$cmd" "$@" ;;
  lint-marketplace|lint-hygiene) "$cmd" "$@" ;;
  lint|fmt|ci) "$cmd" "$@" ;;
  help|--help|-h)
    echo "Usage: scripts/ci.sh <command>"
    echo ""
    echo "Python:      lint-python, lint-quarantine, lint-data-files, fmt-python, test-python,"
    echo "             test-python-cov, test-python-quarantine"
    echo "Frontend:    fe-install, lint-frontend, fmt-frontend, fmt-check-frontend,"
    echo "             build-frontend, typecheck-frontend"
    echo "Marketplace: lint-marketplace"
    echo "Hygiene:     lint-hygiene (publication leaks: docs/notebooks/cookbooks/root)"
    echo "Composite:   lint (all linters), fmt (all formatters), ci (full pipeline)"
    ;;
  *)
    echo "Unknown command: $cmd (run 'scripts/ci.sh help')" >&2
    exit 1
    ;;
esac
