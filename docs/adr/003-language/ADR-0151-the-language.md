# ADR-0151: The language

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: language
- **Date**: 2026-09-23
- **Relations**: taken over from lion1 by [ADR-0147](../001-architecture/ADR-0147-lionagi-2-on-the-lion1-kernel.md); depends on [ADR-0148](../004-actor/ADR-0148-the-actor-and-its-privileges.md) and
  [ADR-0149](../005-run/ADR-0149-the-run.md); the full text of 2026 is on [`release/1.x`](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0151-the-language.md)

## Context

A model writes prose, and somewhere in the prose is what it asks for. The runtime has to read that out without depending on one provider's format for tool calls. The values
in it run over several lines, hold quotes and look like JSON, because that is how a model writes a value.

LNDL is the notation for it. This record is its tag form, which a profile has unless it says otherwise. Two other languages have records of their own:

- `program`: the same requests written as a script ([ADR-0155](ADR-0155-the-program.md)).
- `plain`: the model is told of no command, and nothing in its text is read for one ([ADR-0158](../009-conversation/ADR-0158-branch-and-session-over-the-runtime.md) D2). Of what
  follows only what a backend does holds under it: a native call is part of the text, and a provider's markup around a tag is read (C4).

What a message sets going once it is read is ADR-0149, and what a command goes through is [ADR-0152](../006-command/ADR-0152-command-handling-the-bus-and-hooks.md).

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

- **In `OUT{}`** a bare name is an alias, but for `True`, `False` and `None`, and a list of bare names is a list of aliases. Anything else is a literal. An output of one field
  takes a literal, or one result in a list, and any output takes a dict literal of its fields.
- **An output loses nothing that was written for it.** The model is told, and writes `OUT{}` again, when the message gives a field a value and the output has none, when two
  aliases in a list are for the same field, when one is for no field beside others that are, and when a command that is named has failed. A command beside fields is
  named to be waited for (ADR-0149 C1): when every field is given and it succeeded, the output is taken. In a run that declares no output the value is handed on as it is, a failed
  command's result too.
- **Each construct owns its span.** The text is read once from the start, and whichever construct opens first holds all up to its end. So `OUT{answer: "<lact a>x()</lact>"}`
  is a string, and a tag that stands whole inside a value is part of the value. In the prose a tag in backticks on one line, or in a fence of
  three, is quoted, and is none.
- **A tag that is cut before its `>` takes nothing of what comes next.** It ends where the next tag, `OUT{}` or the end of the text begins. A closing tag closes all the
  same. An opening tag is none and is named.
- **A field counts as written when a tag names it**, also a tag that is left out because it is cut, has no end or has a header that cannot be read.
  It is the first word of the header.
- **A text is read in a time that grows with its length**, also when it repeats one slip up to the model's length limit. An `OUT{` that is never closed and has escaped
  quotes in it is the one shape that is known to take longer: four times as long for twice as many of them. Four thousand took half a second on the
  one machine this was measured on.
- **A quoted string means the string.** In a dict literal a field that takes text gets it as written, and only a field that cannot take text reads it as a literal.
  A field typed `Any` does not say which, and there a text that is a literal is read as one.
- **A pointer stands where a value stands**, never as a key or as a member of a set.
- **What cannot be read is left out and named**, and the rest runs: a header that is none, a tag without its end, an `OUT{}`, a second use of an alias in
  the message, whose first use holds. An `OUT{` that is never closed is prose. A message is refused whole for a call that cannot be read, for a second `OUT{}` (ADR-0149 C1)
  and for the frame of C4.

- **Violated when**: text outside of the three is acted on, a form that the guidance shows the model is not read, or an output is taken
  without a value the message gave one of its fields.
- **Tests**: `tests/runtime/test_lndl.py`, `tests/runtime/test_lndl_reading.py`, `tests/runtime/test_lndl_properties.py`, `tests/runtime/test_actor_edges.py`.

### C2: a long value is written as it is

In the arguments of a `<lact>`: `field=<<TAG`, then the lines, then a line that starts with `TAG`. Nothing between is read or needs escaping, so a script or a code block can be
copied in. On the closing line `TAG` is followed by a comma, a closing parenthesis, the next `name=` or the end of the call. A line
with anything else after it is part of the value, and so is one with a longer word. Before a name with a hyphen or in quotes (C3) the comma has to be there. The lines end in LF
also when they came with CRLF. Without a closing line the value ends at the first closing tag of its call, and loses the blanks at its end. In prose and in a string the opening
is text.

The guidance shows this form first for a value of several lines or with quotes in it, and an `<lvar>` with a pointer to it second. Where all that is wanted is one output
([ADR-0163](../011-operations/ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md) D5), it shows this form alone for the arguments of a call, when the run has commands, and an
`<lvar>` for a long field of the output.

- **Violated when**: a line of a value that was closed is changed beyond its ending, or a closing line in one of these places is not seen.
- **Tests**: `tests/runtime/test_lndl.py`, `tests/runtime/test_lndl_reading.py`, `tests/runtime/test_lndl_guidance.py`.

### C3: a call is read leniently, and the model is told what was supplied

The first of these readings that parses is the call:

1. as it is written
2. with the line breaks inside its strings escaped, those of a triple-quoted string left as they are
3. with the closers that are missing at its end
4. with both
5. any of these with the comma that is missing between two arguments

The next notification names a closer or a comma that was supplied and asks for the call again if it was meant otherwise. An escaped line break changes nothing the model meant,
so it is counted and not told.

- **An argument has the name its Spec gives it.** Python does not take every such name before `=`. A keyword as `from` and a name with a hyphen as `page-url` are read bare,
  and any name is read in quotes, `"page-url"="x"`. That is no repair.
- **A `<lact>` that does not begin like a call**, with a name and a parenthesis, is kept as a value under its alias, and the model is told. It is a shell line or a script, and
  a later command can point at it.
- **A call that no reading reads** is a retry, and the reason names the form of C2 when the call has several lines or a string or a bracket was left open.

A repaired call can be another than the one that was meant. The model is told and can write it again, and the record keeps the text as it came.

- **Violated when**: a closer or a comma is supplied without the model being told, a later reading is taken where an earlier one parses, or a body that is no call is dropped.
- **Tests**: `tests/runtime/test_lndl_reading.py`, `tests/runtime/test_lndl_properties.py`.

### C4: a native call is part of the text, and the runtime's own frame is refused

**The turn is the text of the answer, then each native call in the provider's order**, whether or not tools were offered. A model that was offered none still makes such calls
at times. A backend offers them when it is built for it ([ADR-0157](../008-backends/ADR-0157-backends-and-integrations-on-the-runtime.md) D3).

- A call of an offered tool is written as the `<lact>` of its command.
- With none offered, a call whose name is a tag as the model meant to write it, `lact a1`, `lvar x` or anything with a `>` in it, is written as that tag. Any other becomes a
  `<lact>` with an alias made up for it, which begins with `auto_`. One that names no command of the profile ends as an unknown command, and the model is told. A name that
  a call cannot have, as `from` or `web-search`, is written as `unoffered_tool`, with that name and the arguments the model gave. In a plain chat the call stands in the answer, after the text.
- The backends that ask a provider over HTTP share this (`lionagi/backends/markup.py`), and so it is there that DeepSeek's markup around a tag is read and a closing tag that
  the markup swallowed is supplied. The reader of LNDL knows no provider.

**A message that holds `<system turn=` is refused whole.** Only the runtime writes that frame. A model that writes one goes on as if the results in it were real, which 9 of 50
runs without thinking did. It is found in any case, with any blanks after `system`, with `&lt;` for the `<`, and with the format characters of Unicode (`Cf`, as the zero-width
space) taken out: each of these had passed a match of the exact text. A mention in backticks is refused as well, since no rule on the syntax tells a mention from a frame that is
made to look like one. The reason names the line and quotes it, and asks the model to call it the notice and never to write its tag.

This finds the spellings that a model makes when it copies the frame. One that is built to pass, with a letter from another alphabet or a numeric entity, does. Results that are
made up without the frame are refused by nothing. The guidance says that results arrive in the next message.

- **Violated when**: a part of the turn is dropped, or the turn refused or asked for again, because the provider put a call into a field of its own; or a message with the frame
  has something run.
- **Tests**: `tests/backends/test_markup.py`, `tests/backends/test_openrouter.py`, `tests/runtime/test_actor.py`.

### C5: a message without a construct is legal, and the model is told

It ends nothing by itself (ADR-0149 C1 has the runs in which it is the reply or the answer). Otherwise the next notification says that the turn did nothing, or gave no answer
where one output is all that is wanted, and the second time in a row it shows a call of one of the run's commands as an example, if it has any (ADR-0148 C5). `<edit>` for a
command `edit` is named as no call. When the reply was cut off at the output limit the notification says that in the place of all this. An `<lvar>` that holds `edit(...)` runs
nothing, and is named too.

- **Violated when**: such a message ends a run that has not asked for its text, other than by `max_idle`, or a call inside an `<lvar>` runs.
- **Tests**: `tests/runtime/test_actor.py`, `tests/runtime/test_lndl.py`.

## What was measured

On 50 tasks of SWE-bench 52 of 952 messages could not be read while the values inside the tags were plain Python strings: 21 native calls, 16 with quotes or line breaks in a
string, 7 bare shell lines, 4 values written as `<lact>`, 3 faulty `OUT{}` and one other. With C2, C3 and C4 in place it was 0.9% of the messages instead of 5.5%, with
25 repairs told. This was lion1, before 2.0, and has not been measured again.

## Alternatives considered

- **Refuse each message that does not read.** A turn is lost each time, and in all 7 calls that lacked their closers the provider said that the model had finished.
- **Let the tag's body be the value of a command.** A command has a name and fields that are checked, and a bare body has neither.
- **Use native calls and nothing else.** They are a provider's own format, and have no form for a pointer from one call to another in the same message.
- **Copy a value into each command that uses its alias.** The same text would stand in the message several times.

## Amendment 1 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice.

- **A native call beside text is read.** With no tools offered such a turn used to be refused, or to fail in a plain chat, so that no message would be read by halves. Both
  halves are at hand, and C4 reads them.
- **A native call to a name that LNDL cannot write is an unknown command** (C4). With no tools offered, one to `from` had the whole turn refused, and one to `web-search` was
  kept as a value.
- **D1 to D4 have left as sections.** They named functions. C3 has what D1 decided, C4 what D2 and D4 did, and C2 what D3 did. That a command's alias holds for the whole
  run is ADR-0149 C2.
- **The name of an argument** (C3) was an amendment of 2026-12-26 and is now part of the claim.

## Amendment 2 (2027-01-02): an output loses nothing that was written for it

C1 did not say what becomes of a value that the message gives a field and `OUT{}` does not take up. The runtime left it out without a word. Run on a class with a required
`title` and a `body` that has a default, each of these was taken as the answer after one request, and the `body` was lost:

- `<lvar report.body b>` in the message, and `OUT{report: [t]}` or `OUT{report: {title: "A"}}`
- `OUT{report: [t, b]}` with `b` a plain `<lvar b>`
- one alias used for the title and for the body

Of two aliases for the title the second won. An edit that the output was to wait for could fail, and the output was taken as if it had been made.

Each costs a turn now, and in a run that has no turn left the answer does not fit, where it was one with a part missing. A key that is no field's is still the business of
[ADR-0163](../011-operations/ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md) D9, and a value that names no field and is not in the list is a note of the model's own.

## Amendment 3 (2027-01-02): a tag that is cut, and a slip that is repeated

Both come from failures that were measured on `main` at 591d63c1, and both are in C1 now. What takes their place is the project's own choice.

- **A tag without its `>` ran on to the next `>` in the text.** In `<lact a>f(x=1)</lact`, then `<lact b>g(x=2)</lact>`, the call `b` was dropped without a word. In
  `<lvar x`, then `OUT{report: {title: "A"}}`, then a `>` in the prose, the output was taken for part of the tag. A value under
  `<lvar report.body b` with no `>` after it was lost, and the output taken without it.
- **The reading looked again from each tag for what it had not found from the one before.** Two thousand `OUT{` that nothing closes took 2.1 seconds, and twice as many four
  times as long. One closing tag that is cut before two thousand spaces took 2.5 seconds, and before four thousand eight times as long. The event loop stands still for that
  time, and a model that loops writes far more.

A call whose closing tag is cut is made now where it was named as a tag without its end.

## Amendment 4 (2027-01-02): a field that a faulty tag names counts as written

This comes from a failure that was measured on `main` at b6f640f2, and is in C1 now. What takes its place is the project's own choice.

Amendment 3 had a field count as written when its tag is cut, and only when the rest of the line was a header that can be read. With a value on the same line it was not one. Run on a
class with a required `title` and a `body` that has a default, with the title in a good tag and `OUT{report: [t]}` after it, each of these was taken as the answer after one request,
and the `body` was lost:

- `<lvar report.body b The whole text.</lvar>`, with the `>` left out, and the same without the closing tag
- `<lvar report.body b long>The whole text.</lvar>`, with a word too many
- `<lvar report.body 2b>The whole text.</lvar>`, with an alias that is none

The tag was named in a notice, and no message came after it to carry the notice. Each costs a turn now.

The time of an `OUT{` with escaped quotes that nothing closes still grows with the square of their number. It is nine times shorter than it was, and its number is in C1.
