# AGENT.md

Practical guide for all coding agents working in the LionAGI repository.

## Mission

LionAGI is an async-first SDK for building AI workflows: structured operations, tool calling, graph execution.

Make minimal, correct changes. Preserve API behavior unless explicitly requested. Update tests and docs with every behavioral change.

## Commands

```bash
uv sync --all-extras                        # Install all deps (NEVER use pip)
uv run pytest                               # Run all tests (parallel, -n auto)
uv run pytest tests/path.py -v              # Run specific test file
uv run pytest tests/path.py::test_func -v   # Run specific test function
uv run pytest -m unit                       # By marker; see pyproject.toml for the full marker list
uv run pytest -n0 -s tests/path.py          # Debug: no parallelism, show stdout
uv run pytest --cov=lionagi                 # With coverage
uv run ruff format . && uv run ruff check --fix .  # Format + autofix lint
uvx pre-commit run -a                       # All hooks (file sanity, ruff, pyupgrade, markdownlint)
uv build                                    # Build wheel
```

CI tests Python 3.11-3.14 on PRs into `main` and on `main`/`develop` pushes; other PRs run 3.11 and 3.14. Async mode is auto-detected.

## Repository Map

- `lionagi/conversation/` — `Branch`, `Session`, `iModel`, how one run is queued, opened and recorded, and the classes a program is handed: messages, `Tool`, `Element`, memory, context providers
- `lionagi/runtime/` — the actor that runs a model with tools, its handlers, its record and its stores
- `lionagi/backends/` — one module per provider API or command-line agent, the MCP client and server
- `lionagi/backends/configs/` — one TOML file per provider: its address, key variable, models and context windows, prices. Change a fact there, not in the code
- `lionagi/handlers/` — the tools that ship with lionagi: files, search, shell, web
- `lionagi/operations/` — what a Branch can be asked to do, one file each: run, communicate, operate, parse, ReAct, act; the builder and `flow`
- `lionagi/project.py` — a directory with profiles, flows and the store of what ran; what the two apps are built on
- `apps/cli/`, `apps/mcp/` — the packages `lionagi-cli` (`lion`) and `lionagi-mcp`, released with lionagi under its version; tests in `tests/apps/`
- `lionagi/plugins/` — discovery and trust of plugins
- `lionagi/ln/` — concurrency utils (alcall), fuzzy JSON, sentinels
- `lionagi/testing/` — scripted models for tests without a provider
- `li`, Studio, the agent layer and the providers of 1.x: on the `release/1.x` branch, with their tests, examples and guides. A fix to them is a pull request into that branch.
- `tests/` — mirrors package structure
- `benchmarks/` — micro-benchmark runners and baselines

## Architecture Invariants

- No part of lionagi imports another in a circle, and only `conversation`, `operations`, `project` and `testing` import `conversation` or `operations` when they are loaded. `tests/test_imports.py` holds both.
- `import lionagi` loads names on first use; `tests/test_imports.py` pins what it may load.
- `Session.flow()`: multiple ops with the same `branch=` reference reuse the Branch without cloning.

When editing `conversation/` or `operations/`: preserve these contracts unless the task explicitly changes behavior with tests + docs.

## Testing Strategy by Change Type

- `lionagi/<package>/*` → `tests/<package>/*`
- `lionagi/ln/*` → `tests/ln/*`, `tests/libs/concurrency/*`
- `lionagi/runtime/*` → `tests/runtime/*`
- `docs/**` → `tests/docs/*`, which runs every Python example of the guides

### Proving a guard is actually covered

A test that fails when you revert the whole fix proves only that *some* part of it matters. When a change has more than one part, revert each part on its own and check that the test still fails. Parts frequently reach the same outcome by different paths, and a part that stays green when reverted alone is pinned by nothing.

A part that is individually redundant is not necessarily wrong — redundancy across entry points is often deliberate. What is wrong is the belief that a test covers it. Find the caller where that part is *not* redundant and pin it there.

## Coding Standards

- Line length: 100 chars (`ruff format` + `ruff check`; `[tool.ruff]` in `pyproject.toml` is the source of truth). Target `py311`.
- Ruff lint selects `E F W B I UP N S A` (incl. bugbear, isort, pyupgrade, naming, bandit).
- A module under `lionagi/` with public names lists them in an `__all__` tuple right below its imports. A new file needs no licence header; one a file has stays.
- Reuse existing abstractions before creating new ones — `lionagi.ln` (`alcall`, `fuzzy_json`, `json_dumps`, sentinels), `Element`, `iModel`. Don't fork near-duplicates.
- What Python 3.11 has is used from Python. A lionagi helper is for what it does not have: `alcall` for bounded parallel calls with retries, `fuzzy_json` for JSON that a model wrote.
- Keep code async-safe; avoid blocking calls in async execution paths.
- Follow existing typing patterns; add type hints on new/changed public APIs.
- Keep changes surgical: do not refactor unrelated modules in the same patch.
- A public name is removed or renamed directly, without an alias or a warning first, and the change is listed in the changelog. See [docs/governance/standards/deprecation-policy.md](docs/governance/standards/deprecation-policy.md).

## Common Pitfalls

- Forgetting `await` in async flows.
- Introducing sync I/O inside hot async paths.
- Changing `Branch` defaults or message behavior without test updates.
- Adding provider-specific assumptions to generic protocol/operation layers.

## Change Workflow

1. Read adjacent code and existing tests.
2. Implement minimal patch.
3. Add/update tests to protect behavior.
4. Run focused tests first; then `uv run pytest`.
5. Update docs for user-visible changes.
