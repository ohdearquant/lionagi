---
adr: ADR-NNNN
status: proposed
kind: retrospective
implementation: implemented
area: the-name-of-its-topic-folder-without-the-number
date: YYYY-MM-DD
---

# ADR-NNNN: <what is decided, as a noun phrase>

**Relations**: the records this one extends, depends on or replaces. Without any, the line is left out.

## Context

What made a decision necessary, in a few sentences: what a program or a model could not do, what
failed, what was measured. Then each word the record uses in a sense of its own, with its meaning.

## Decisions

### D1: <the decision in one sentence>

What holds, in the present tense, as exactly as a reader needs who works from it: the signature, the
fields, the order, what happens on an empty or a wrong input. A number has its unit, its default and
the reason for its size. What the decision does not cover, and what it costs, stand here too.

A decision that was asked for, that answers a failure or that follows a contract from outside says so
(see "Where a decision comes from" in `README.md`).

- **Violated when**: what a reader would see if the code no longer did this.
- **Tests**: the files or the test functions that would fail.

### D2: …

A decision keeps its number for good, because other records and the code name it.

## Alternatives considered

- **<Alternative>**: what it would have given, and why it was not taken.

## Amendments

A later change is written into the decision it changes. An amendment has its date, what it changed
and why, and where a part that left has gone.

---

The values of the front matter:

- `status`: `proposed`, `accepted`, `superseded` or `deprecated`. What one word can not say, a part that
  waits for instance, is a line `**Status**:` above the relations.
- `kind`: `retrospective` (what the code does today) or `aspirational` (what is decided and not built).
- `implementation`: `not-started`, `partial` or `implemented`. For `partial`, the record says what landed
  and what is left.

A record may have `## Claims`, with the numbers C1, C2, …, before its decisions or in their place: what
holds and can be tried, where a decision is a choice between ways.

A record is as long as its decisions need. It leaves out what the code says by itself, how the work
was ordered and who checked it. A gap between the code and what it should do is an issue, and a
record does not hold a list of them.
