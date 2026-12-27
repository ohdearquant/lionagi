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

- `lionagi/conversation/` — `Branch`, `Session`, `iModel`, and what each operation of a Branch does
- `lionagi/runtime/` — the actor that runs a model with tools, its handlers, its record and its stores
- `lionagi/backends/` — one module per provider API or command-line agent, the MCP client and server
- `lionagi/handlers/` — the tools that ship with lionagi: files, search, shell, web
- `lionagi/operations/` — parse, operate, ReAct, interpret, act; the graph builder and `flow`
- `lionagi/session/` — signals, the observer, control directives, exchange
- `lionagi/protocols/` — core types: messages, graph, generic, action
- `lionagi/hooks/`, `lionagi/plugins/` — the hook bus; discovery and trust of plugins
- `lionagi/ln/` — concurrency utils (alcall, bcall), fuzzy JSON, sentinels
- `lionagi/testing/` — scripted models for tests without a provider
- `lionagi/migration/` — converts data saved by 1.x
- `li`, Studio, the agent layer and the providers of 1.x: on the `release/1.x` branch, with their tests, examples and guides. A fix to them is a pull request into that branch.
- `tests/` — mirrors package structure
- `benchmarks/` — micro-benchmark runners and baselines

## Architecture Invariants

- `lionagi.runtime` imports nothing of lionagi outside itself. `lionagi.backends` and `lionagi.handlers` import only the runtime and themselves. Tests hold all three to it.
- `import lionagi` loads names on first use; `tests/test_import_laziness.py` pins what it may load.
- `Session.flow()`: multiple ops with the same `branch=` reference reuse the Branch without cloning.
- An argument or a name that 1.x had and 2.0 does not is refused by name, never swallowed by `**kwargs`.

When editing `conversation/` or `operations/`: preserve these contracts unless the task explicitly changes behavior with tests + docs.

## Testing Strategy by Change Type

- `lionagi/<package>/*` → `tests/<package>/*`
- `lionagi/ln/*` → `tests/ln/*`, `tests/libs/concurrency/*`
- `lionagi/runtime/*` → `tests/runtime/*`, which must cover every line and branch of the package
- `docs/**` → `tests/docs/*`, which runs every Python example of the guides

### Proving a guard is actually covered

A test that fails when you revert the whole fix proves only that *some* part of it matters. When a change has more than one part, revert each part on its own and check that the test still fails. Parts frequently reach the same outcome by different paths, and a part that stays green when reverted alone is pinned by nothing.

A part that is individually redundant is not necessarily wrong — redundancy across entry points is often deliberate. What is wrong is the belief that a test covers it. Find the caller where that part is *not* redundant and pin it there.

## Coding Standards

- Line length: 100 chars (`ruff format` + `ruff check`; `[tool.ruff]` in `pyproject.toml` is the source of truth). Target `py311`.
- Ruff lint selects `E F W B I UP N S A` (incl. bugbear, isort, pyupgrade, naming, bandit).
- New or materially changed `.py` files under `lionagi/` should keep/add the Apache-2.0 SPDX header, `from __future__ import annotations`, and an `__all__` tuple for public surface.
- Reuse existing abstractions before creating new ones — `lionagi.ln` (`alcall`, `bcall`, `race`, `retry`, `fuzzy_json`, `json_dumps`, sentinels), `Pile`/`Progression`/`Element`, `iModel`. Don't fork near-duplicates.
- Prefer LionAGI-native primitives over naked stdlib/third-party calls when a local helper exists. Examples: `alcall`/`bcall` over raw gather loops, `json_dumps`/`fuzzy_json` over direct `json` on model/provider payloads, `now_utc`/`to_uuid` over ad hoc time/UUID handling. Raw stdlib is fine at process boundaries when no LionAGI abstraction applies.
- Keep code async-safe; avoid blocking calls in async execution paths.
- Follow existing typing patterns; add type hints on new/changed public APIs.
- Keep changes surgical: do not refactor unrelated modules in the same patch.
- Preserve backward compatibility unless the request explicitly allows breaking changes. Removing or renaming a public name (`__all__` export, hook name, provider identifier) requires an alias, a `DeprecationWarning`, and a CHANGELOG entry before removal. See [docs/governance/standards/deprecation-policy.md](docs/governance/standards/deprecation-policy.md).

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
