# ADR-0122: Feature boundaries and optional runtime profiles

- **Status**: Accepted
- **Kind**: Aspirational
- **Implementation-status**: implemented
- **Area**: architecture
- **Date**: 2026-08-16
- **Relations**: says for the packages of [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md) what each may import;
  [ADR-0165](ADR-0165-what-three-earlier-records-mean-for-2-0.md) D1 says that an import registers nothing

## Context

This record was written in August 2026 for a package that held a command line, a server, Studio, a state database and many providers, which
imported one another in circles. Those are on `release/1.x`, and so is
[the record as it was](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0122-feature-boundaries-and-optional-runtime-profiles.md),
with D1 to D8, their phases and their acceptance criteria. `main` is the library. This is what holds for it.

## Decision

### D7: lionagi is one distribution

The library is one package, `lionagi`. Publishing a part of it on its own is a decision for a new record, which says who needs the part without
the rest.

### D9: what a part of lionagi may import

A part is a module or a folder directly under `lionagi`. These rules are the project's own choice. Each has its reason beside it.

- **No circle.** No two parts need each other to load. Python runs the one that is imported first with the other half made, so a circle works or
  fails by which module a program happens to name first.
- **Nothing below imports the top.** Only `conversation`, `operations`, `testing` and the names of the package itself may import `conversation` or
  `operations` when they load. So a program can use the runtime, a backend or a handler without them.
- **What does not count** is an import inside a function and one for a type checker. `Branch.operate` is a method whose work is in
  `operations`, which is built on `Branch`.
- **`import lionagi` is light.** It loads `ln`, the version and no package but `typing_extensions`. Each public name is loaded when it is first
  used.
- **`import lionagi` does nothing outside its process**, and neither does the use of a public name: no connection, database, thread or process, no
  file written, nothing read in the home folder, and the environment and the import path as they were.
- **A package that a module of lionagi needs to load is required, and an extra names one that is imported only when it is used.** There are four
  required ones, `httpx`, `pydantic`, `typing-extensions` and `tiktoken`, which counts the tokens of a request, and three extras of one package each, `rich`, `pandas` and `xml`. `pytest`
  and `ipython` are in neither: who wants the helpers that need them has them. Python's own `ImportError` names the one that is missing.

- **Violated when**: two parts need each other to load; a part below imports `conversation` or `operations` when it loads; `import lionagi` loads a
  second package or does something outside its process; or `pyproject.toml` asks for a package that no module imports, or leaves out one that a
  module needs.
- **Tests**: `tests/test_imports.py`, `tests/test_dependencies.py`. CI also installs the package with no extra and imports its public parts.

## Consequences

- A new import between two parts needs no entry anywhere, as long as it makes no circle and does not point at the top.
- An import at the time of a call can still join two parts in both directions. That is seen in review and by no test.

## Alternatives considered

- **A row for each part with exactly what it imports.** Amendment 1 had it. Every new import between two parts changed the table too, also one that
  was right.
- **A tool that checks imports from a configuration.** It is a new dependency for two rules that one test holds,
  `test_no_part_imports_in_a_circle_or_upward`.
- **One loader for optional packages, with an error class of its own.** Three extras of one package each need no loader.

## Amendment 1 (2027-01-01): the boundaries of 2.0

Added D9 for the library and said which of D1 to D8 hold on `main`. Of those D7 does, and D9 takes the place of D1, D3 and D6.

## Amendment 2 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the
project's own choice.

- **The table of imports is gone** (D9). It had to be changed with every import, and nobody had asked for it. Two rules stay.
- **D1 to D6 and D8 have left this copy.** None was for 2.0. They are in the record on `release/1.x`.
  One sentence of D5 holds for 2.0 too, that a secret stays out of errors and of what is printed, and it is kept where it is done. A backend takes
  the key out of all that a provider sends back, its errors included ([ADR-0157](../008-backends/ADR-0157-backends-and-integrations-on-the-runtime.md) D2,
  `test_an_echo_of_the_key_on_any_route_reaches_neither_the_error_nor_the_envelope` in `tests/backends/test_openrouter.py`), and the settings show
  no key (`test_a_secret_is_read_by_its_name_and_not_shown` in `tests/test_config.py`).
- **D7 has lost its seven conditions** for a split. They were for the package of 1.x.
