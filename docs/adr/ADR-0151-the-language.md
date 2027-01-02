# ADR-0151: The language

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: utilities
- **Date**: 2026-09-23
- **Relations**: taken over from lion1 by [ADR-0147](ADR-0147-lionagi-2-on-the-lion1-kernel.md); depends on [ADR-0148](ADR-0148-the-actor-and-its-privileges.md) and
  [ADR-0149](ADR-0149-the-run.md); the full text of 2026 is on
  [`release/1.x`](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0151-the-language.md)

## Context

A model writes prose, and somewhere in the prose is what it asks for. The runtime has to read that out without depending on one provider's format for tool calls. The values
in it run over several lines, hold quotes and look like JSON, because that is how a model writes a value.

LNDL is the notation for it. This record is its tag form, which a profile has unless it says otherwise. Two other languages have records of their own:

- `program`: the same requests written as a script ([ADR-0155](ADR-0155-the-program.md)).
- `plain`: the model is told of no command, and nothing in its text is read for one. None of what follows holds under it
  ([ADR-0158](ADR-0158-branch-and-session-over-the-runtime.md) D2).

What a message sets going once it is read is ADR-0149, and what a command goes through is [ADR-0152](ADR-0152-command-handling-the-bus-and-hooks.md).

- **alias**: the name a model gives to a value or to a command's result.
- **pointer**: `*alias`, which stands for that value or result and is looked up when the command runs.
- **native call**: a provider's own structured tool call, in a field beside the text.

## Decision

### C1: there are three constructs, and everything else is prose

```text
<lvar alias>value</lvar>                        name a value
<lvar spec.field alias>value</lvar>              name a value that fills one field of an output
<lact alias>name(field=..., x=*other)</lact>     ask for something to happen
OUT{spec: [alias, ...], other: literal}          finish with the output
```

- **In `OUT{}`** a bare name is an alias and anything else a literal. An output of one field takes a literal, or one result in a list, and any output takes a dict literal of
  its fields.
- **Each construct owns its span.** The text is read once from the start, and whichever construct opens first holds all up to its end. So `OUT{answer: "<lact a>x()</lact>"}`
  is a string, and a tag that stands whole inside a value is part of the value. A tag in backticks in the prose is quoted, and is none.
- **A quoted string means the string.** In a dict literal a field that takes text gets it as written, and only a field that cannot take text reads it as a literal.
- **A pointer stands where a value stands**, never as a key or as a member of a set.
- **What cannot be read is left out and named**, and the rest runs: a header that is none, a tag without its end, an `OUT{}`, a second use of an alias. A
  message is refused whole for a call that cannot be read, for a second `OUT{}` (ADR-0149 C1) and for the frame of C4.

- **Violated when**: text outside of the three is acted on, or a form that the guidance shows the model is not read.
- **Tests**: `tests/runtime/test_lndl.py`, `tests/runtime/test_lndl_reading.py`, `tests/runtime/test_lndl_properties.py`.

### C2: a long value is written as it is

`field=<<TAG`, then the lines, then a line that starts with `TAG`: nothing between is read or needs escaping, so a script or a code block can be copied in. After `TAG` the
closing line may hold a comma, a closing parenthesis, the next `name=` or the end of the call, and a longer word is not `TAG`. The lines end in LF also when they came with
CRLF. Without a closing line the value ends at the first closing tag of its call. In prose and in a string the opening is text.

The guidance shows this form first for a value of several lines or with quotes in it, and an `<lvar>` with a pointer to it second.

- **Violated when**: a line of the value is changed beyond its ending, or a closing line in one of these places is not seen.
- **Tests**: `tests/runtime/test_lndl.py`, `tests/runtime/test_lndl_reading.py`, `tests/runtime/test_lndl_guidance.py`.

### C3: a call is read leniently, and the model is told what was supplied

The first of these readings that parses is the call:

1. as it is written
2. with the line breaks inside its strings escaped
3. with the closers that are missing at its end
4. with both
5. any of these with the comma that is missing between two arguments

The next notification names a closer or a comma that was supplied and asks for the call again if it was meant otherwise. An escaped line break changes nothing the model meant,
so it is counted and not told.

- **An argument has the name its Spec gives it.** Where Python does not take the name before `=`, as with `from` or `page-url`, it is read bare or in quotes,
  `"page-url"="x"`. That is no repair.
- **A `<lact>` that holds no call is kept as a value** under its alias, and the model is told. It is a shell line or a script, and a later command can point at it.
- **A call that no reading reads** is a retry, and the reason names the form of C2 where that would have helped.

A repaired call can be another than the one that was meant. The model is told and can write it again, and the record keeps the text as it came.

- **Violated when**: a closer or a comma is supplied without the model being told, or a body that is no call is dropped.
- **Tests**: `tests/runtime/test_lndl_reading.py`, `tests/runtime/test_lndl_properties.py`.

### C4: a native call is part of the text, and the runtime's own frame is refused

**The turn is the text of the answer, then each native call in the provider's order**, whether or not tools were offered. A model that was offered none still makes such calls
at times. A backend offers them when it is built for it ([ADR-0157](ADR-0157-backends-and-integrations-on-the-runtime.md) D3).

- A call of an offered tool is written as the `<lact>` of its command.
- With none offered, a call named `lact...` or `lvar...` is the tag the model meant, and any other becomes a `<lact>` with an alias made up for it. One that names no command of
  the profile ends as an unknown command, and the model is told.
- Each backend does this for its provider (`lionagi/backends/markup.py`), and so it is there that DeepSeek's markup around a tag is read and a closing tag that it
  swallowed is supplied. The reader of LNDL knows no provider.

**A message that holds `<system turn=` is refused whole.** Only the runtime writes that frame. A model that writes one goes on as if the results in it were real, which 9 of 50
runs without thinking did. Any case and spacing counts, as do `&lt;` and zero-width characters, and a mention in backticks is refused as well: no rule on the syntax tells a mention from a frame
that is made to look like one. The reason names the line, and asks the model to call it the notice.

This finds the spellings that a model makes when it copies the frame. One that is built to pass, with a letter from another alphabet, does. Results that are made up without the
frame are refused by nothing, and the guidance says that they arrive in the next message.

- **Violated when**: a part of the turn is dropped because the provider put it into a field of its own, or a message with the frame has something run.
- **Tests**: `tests/backends/test_markup.py`, `tests/backends/test_openrouter.py`, `tests/runtime/test_actor.py`.

### C5: a message without a construct is legal, and the model is told

It ends nothing by itself (ADR-0149 C1 has the runs in which it is the reply or the answer). Otherwise the next notification says that the turn did nothing, and the second time
in a row it shows a call as an example. `<edit>` for a command `edit` is named as no call. An `<lvar>` that holds `edit(...)` runs nothing, and is named too.

- **Violated when**: such a message ends a run that waits for an output, or a call inside an `<lvar>` runs.
- **Tests**: `tests/runtime/test_actor.py`, `tests/runtime/test_lndl.py`.

## What was measured

On 50 tasks of SWE-bench 52 of 952 messages could not be read while the values inside the tags were plain Python strings: 21 native calls, 16 with quotes or line breaks in a
string, 7 bare shell lines, 4 values written as `<lact>`, 3 faulty `OUT{}` and one other. With the readings of C3 it was 0.9% of the messages instead of 5.5%, with 25
repairs told. This was lion1, before 2.0, and has not been measured again.

## Alternatives considered

- **Refuse each message that does not read.** A turn is lost each time, and in all 7 calls that lacked their closers the text was otherwise complete.
- **Let the tag's body be the value of a command.** A command has a name and fields that are checked, and a bare body has neither.
- **Use native calls and nothing else.** They are a provider's own format, and have no form for a pointer from one call to another in the same message.
- **Copy a value into each command that uses its alias.** The same text would stand in the message several times.

## Amendment 1 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice.

- **A native call beside text is read.** With no tools offered such a turn used to be refused, or to fail in a plain chat, so that no message would be read by halves. Both
  halves are at hand, and C4 reads them.
- **D1 to D4 have left as sections.** They named functions. What they decided is in C3, C4, C2 and C4, in this order.
- **The name of an argument** (C3) was an amendment of 2026-12-26 and is now part of the claim.
