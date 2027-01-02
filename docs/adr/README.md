# Architecture Decision Records

This directory is the canonical ADR corpus for lionagi. Records whose code is only in the 1.x
line are on the `release/1.x` branch, listed [below](#records-on-release1x), with the earlier
"v0" corpus and the ledger that says what became of each of its records.

Each ADR follows `TEMPLATE.md` and is exactly one of two kinds:

- **Retrospective** — records what the code does today.
- **Aspirational** — records a target state that is decided but not yet implemented.

A gap between a retrospective truth and an aspirational target is an issue, never a blurred
document.

Kind describes what the document is and never changes as code lands. How much of a decided
target has actually shipped is recorded in the separate, mutable `implementation`
field of its front matter (see `TEMPLATE.md`), updated as implementation progresses without a formal
amendment.

## Where a decision comes from

A decision that has one of these origins names it where it stands, in the text or in the amendment
that made it:

- a request of the maintainer, with its date,
- a failure that happened, with its issue, its commit or what was measured,
- a contract from outside, such as a published format, a provider's documentation or a license.

A decision that names none is the project's own choice. Many of these were taken over from lion1,
the runtime that 2.0 grew out of. Nothing outside the project asks for such a decision, so it can be
changed when it costs a program more than it gives, and a record says what it costs where that is
known.

## Status lifecycle

An ADR is authored `proposed`. The flip to `accepted` has an owner and a trigger: **the PR
that merges the ADR's first dependent implementation also flips its status**, and whoever
merges that PR owns the flip. When an implementation has already merged while the record
still reads `proposed`, the correction is an immediate docs follow-up, not a debt to
accumulate. Decisions inside one ADR are separable: where only some decision clauses have
shipped or one clause is blocked on an external dependency, a `**Status**:` line under the title
says so per-clause and names what landed and what remains.

## Layout

A record is `NNN-<topic>/ADR-NNNN-<slug>.md`. A topic is a part of the library, and its number only
orders the folders. A topic can hold several records, and the `area` of a record is the name of its
folder. [INDEX.md](INDEX.md) lists them all; `scripts/gen_adr_index.py` writes it from the front matter of
each record, and a test fails when it is stale.

## Numbering

A new record takes the number after the highest one, those of `release/1.x` included. A record keeps its
number when it moves to another folder, and the code and the other records name it by that number. A number
that no record has stays unused.

## Records on release/1.x

Their numbers stay taken. Each is at
[`docs/adr` of that branch](https://github.com/ohdearquant/lionagi/tree/release/1.x/docs/adr):
0002, 0003, 0007, 0012, 0013, 0016, 0017, 0018, 0021, 0022, 0024, 0027, 0028, 0029, 0030, 0034,
0035, 0036, 0037, 0038, 0041, 0042, 0043, 0044, 0047, 0048, 0051, 0055, 0056, 0057, 0058, 0059,
0060, 0062, 0063, 0064, 0065, 0066, 0068, 0069, 0070, 0071, 0072, 0073, 0076, 0077, 0078, 0079,
0080, 0081, 0082, 0083, 0086, 0087, 0090, 0091, 0093, 0094, 0095, 0104, 0105, 0106, 0107, 0108,
0109, 0110, 0111, 0113, 0114, 0115, 0116, 0117, 0118, 0120, 0121, 0123, 0124, 0125, 0126, 0127,
0128, 0129, 0130, 0131, 0132, 0133, 0134, 0135, 0136, 0137, 0138, 0139, 0140, 0141, 0142, 0143,
0144, 0145.
