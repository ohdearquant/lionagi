# Roadmap

lionagi has two release lines.

| Line | Branch | What it holds |
|------|--------|---------------|
| 1.x | `release/1.x` | The library as 1.0 to 1.6 released it, `lionhub`, Lion Studio, the editor extension and the `li` command. |
| 2.0 | `main` | The library alone: `Branch`, `Session`, `iModel`, the operations and flows, on a new runtime with its own model backends and tools. |

[ADR-0147](adr/ADR-0147-lionagi-2-on-the-lion1-kernel.md) records why lionagi 2 is a
new major version and what it brings over from 1.x.

## What 1.x gets

1.x is what `pip install lionagi` installs until 2.0.0 is final, planned for March 2027.
It gets security fixes and fixes for data loss, on its published API, for at least six
months after that, and until at least 2027-09-30. `lionhub`, Lion Studio, the `li` command and the scheduler stay
installable from 1.x for as long as the line is maintained:

```text
pip install "lionagi<2"
```

2.0.0 has no command-line program. A program that needs `li`, Lion Studio or `lionhub`
should require `lionagi<2`, so that the final 2.0.0 does not replace it.

## Prepare for 2.0

2.0 is a beta. It is installed only when the version is named, best in an environment of
its own, and [has its own docs](https://ohdearquant.github.io/lionagi/2.0/):

```text
pip install "lionagi>=2.0.0b1"
```

1. **Run your tests on 1.6.0 with warnings shown.** `python -W default` shows them, and
   pytest does so by itself. Each use that 2.0.0 removes warns with the line of your
   program and what to use instead. The removals are listed in
   [ADR-0158](adr/ADR-0158-branch-and-session-over-the-runtime.md) D9 and Amendment 1,
   and in [ADR-0159](adr/ADR-0159-the-operations-and-a-flow-over-the-runtime.md) D8 with
   its Amendments 1 and 4.
2. **Check stored data.** `li state report-old-names` lists the class names in a state
   store that 2.0.0 does not load, and `python -m lionagi.migration convert` rewrites the
   removed module paths in copies of stored files.
   [Converting 1.x data](migration/1.x-to-2.0.0-data.md) describes both.
