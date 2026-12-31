# ADR-0163: One `Spec` and `Operable`, and the operations on the runtime

- **Status**: Proposed
- **Kind**: Aspirational
- **Implementation-status**: not-started
- **Area**: operations
- **Date**: 2026-12-30
- **Relations**: amends [ADR-0148](ADR-0148-the-actor-and-its-privileges.md) C1, C2, C3 and D1,
  [ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md) D1, D2, D3 and D10,
  [ADR-0162](ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md) (the last required check) and
  [ADR-0022](ADR-0022-composed-branch-operation-pipeline.md) D2

## Context

The facts below were read, and the small ones run, at commit `19c1796f370a49fc493c3cefdadf6de7bd0505a7`.

**P1. Two pairs of classes have one name.**

| | `lionagi.ln.types` | `lionagi.runtime.spec` |
| --- | --- | --- |
| `Spec` | one field: a type, a name, a default, validators, words for the model | another name for `type[BaseModel]`: a command, or an output |
| `Operable` | an ordered, immutable set of `Spec`s, which makes a pydantic model of all or some of them | a mutable table of commands by name |
| used by | `operate`, `ReAct`, `Structure`; exported from `lionagi` | the actor, its profiles, the tool server of a command-line agent |

The second pair came with the runtime. A reader who follows `Spec` from `operate` to the actor changes its meaning on the way.

**P2. The runtime cannot narrow a command.** A profile names the commands a model may use, whole or not at all. To offer
`delete` without its `force`, a program writes a second class and a second handler. The first pair does this in one argument,
`create_model(exclude={"force"})`, and nothing connects it to a command.

**P3. `operate` has a machine of its own under it.** The runtime offers tools as commands, validates an output, tells the model
what was wrong and asks again, and keeps all of it on one record. `operate` does each of these again: it asks for calls as JSON
fields of the answer (`action_required`, `action_requests`), reads them back, repairs a wrong answer with a prompt of its own that
shows the text again, and merges the results into the model it returns. ADR-0159 D3 kept this so that
a program sends what it sent in 1.x, and left the change to a record of its own. The maintainer has since decided that the calls a
program writes stay and that what is under them follows the runtime. This is that record.

**P4. Three classes build the same form.** `Step`, `Operative` and `Structure` each put `reason` and the three action fields into an
`Operable`, and make a model for the request and one for the response.

| Concern | Decision |
| --- | --- |
| Which pair stays | D1: that of `lionagi.ln.types`; the runtime's goes |
| What it is used for | D2: the arguments of a command, the commands of an actor, and the outputs of a run |
| Narrowing a command | D3: a profile may give an `Operable` in place of names |
| What a program writes | D4: `operate`, `ReAct`, `communicate`, `parse` and `run` keep their arguments |
| How `operate` works | D5: one run of the runtime, with tools as commands and the answer as its output |
| The other operations | D6: `communicate` and `parse` on the same run; `ReAct` keeps its rounds |
| What leaves | D7: `Operative`, `Step` and `Structure` |
| Whether models do as well | D8: measured before it lands, against a bar set here |
| Order | D9: three changes |

Out of scope:

- `Session.flow`, the builder and `Graph`. The maintainer has decided that `Graph` leaves lionagi. What the flow keeps in its place
  is another record.
- Where `lionagi.operations` and `lionagi.protocols` live in the end.
- The command language (ADR-0151) and the prompts of the runtime.

## Decision

### D1: one pair, that of `lionagi.ln.types`

`Spec` is one named type with what is said of it. `Operable` is an ordered set of them, each name once. Both stay where they are, with
the methods they have, and stay exported from `lionagi`.

`lionagi.runtime.Spec` and `lionagi.runtime.Operable` leave. No release of 2.0 has had them, so no warning is owed. What is left of
`lionagi/runtime/spec.py` is what the runtime says of a pydantic class and how it reads one: `spec_name`, `field_key`, `field_keys` and
`render_guidance`. They take the class, as today.

The runtime then imports `lionagi.ln.types`. The last required check of ADR-0162 becomes: no module under `lionagi/runtime`,
`lionagi/backends` or `lionagi/handlers` imports one of the three packages, except `lionagi.ln.types`.

### D2: where the pair is used

The same two classes at two levels, because each level is a set of typed names:

| Level | A `Spec` is | An `Operable` is |
| --- | --- | --- |
| a form | a field | the fields of one command, or of one output |
| an actor, or a run | a command or an output: `Spec(Delete, name="delete")` | all commands of an actor, or all outputs of a run |

```python
# a form made of fields
delete = Operable(
    [
        Spec(str, name="path", description="which file"),
        Spec(bool, name="force", default=False, description="a directory too"),
    ],
    name="delete",
)
actor.register(Handler(delete, delete_file))


# the same command as a class, which stays the plain way for a form that is fixed
class Delete(BaseModel):
    """Delete a file."""

    path: str = Field(description="which file")
    force: bool = False


actor.register(Handler(Delete, delete_file))

actor.operable  # Operable: one Spec for each command, in the order they were registered
RunRequest(emits=(Report,))  # or emits=(report_operable,), or a Spec that names either
```

Wherever a form is taken, three things are accepted: a pydantic class, an `Operable` of fields, or a `Spec` whose type is a class. One
function of the runtime makes the `Spec` of any of them, and everything after it sees only that:

```python
def as_spec(form: type[BaseModel] | Operable | Spec) -> Spec: ...
```

- A class: `Spec(cls, name=spec_name(cls))`. `__spec_name__` keeps its meaning.
- An `Operable`: `Spec(op.create_model(), name=op.name)`. One without a name, or with a field that has none, is a `ValueError`.
- A `Spec`: as it is. Its type has to be a pydantic class and it has to have a name; anything else is a `TypeError`.
- The type of the `Spec` is still the one schema. The model reads it and the arguments are validated by it (ADR-0148 C1). A `Spec` or
  an `Operable` is a way to write that class, and there is no second schema beside it.
- `Handler.spec` is this `Spec`. `actor.operable` is replaced by a new one when a command is registered, because an `Operable` does not
  change. Another class under a taken name is refused as today, and the same class again is not an error.

`Operable` gains one keyword, `doc`, the first line a model reads of a form. A class has its docstring for this.

### D3: a profile may narrow a command

```python
Profile("reader", specs=frozenset({"read", "search"}))  # by name, as today
Profile(
    "careful",
    specs=Operable(
        [
            Spec(delete.create_model(exclude={"force"}), name="delete"),
        ]
    ),
)
```

The second profile's model is told of `delete` with `path` alone. Two runs of one actor can hold the whole command and the narrowed
one at the same time, under one name and one handler.

- **What is checked before the first turn.** `Actor.check` refuses, with a `ProfileError`, a `Spec` whose name is no command of the actor,
  one with a field the command does not have, and one that leaves out a field the command requires.
- **What a call goes through.** The arguments are validated by the narrowed form. A request of the command's own class is then made from
  the fields the call set, and that validates again. The privilege check, the hooks and the handler see the command's own class and
  never the narrowed one. A field left out has the default of the command.
- **A field that was taken away is refused.** The call has `reason="invalid"`, names the field, and the handler is not entered. Pydantic
  ignores a key it does not know unless a class forbids it, so with the class alone a `force: true` would be dropped without a word. The
  model would then believe it had been heard. The check is the runtime's and does not depend on the settings of the class.
- **The other way in.** A command-line agent is served tools over MCP, and that server reads the form from the actor's handlers today.
  It reads the profile's. Otherwise the agent would be offered the whole command.
- **What it is not.** Narrowing takes fields away. It does not say which values a field may have: a narrower type of the same field works,
  because both forms validate, and whether it is in truth narrower is not checked. A privilege (ADR-0148 C4) stays the gate on what a
  handler may do.

### D4: what a program writes stays

`operate(instruction=, guidance=, context=, ...)`, `ReAct`, `communicate`, `parse` and `run` keep every argument they have, what they return
and what they raise. `Branch.operate` returns an instance of the class given as `response_format`, with `reason`, the declared fields and
the action fields beside its own when they were asked for.

One argument takes more. `response_format=` takes an `Operable` of fields as well, and the result is an instance of the model made of it.
Today an `Operable` there returns the reply's text, for a reader that went to 1.x with the hub. The guide has a row for it.

`operate` declares its two forms as one `Operable`, which is what `include` and `exclude` are for:

```python
form = Operable([*reason, *field_models, *action_fields], name=...)
asked = form.create_model(base_type=response_format, exclude=ACTION_FIELDS)  # the output of the run
returned = form.create_model(base_type=response_format)  # what the program gets
```

`action_required`, `action_requests` and `action_responses` are no longer asked of the model. They are filled from the calls it made.

### D5: `operate` is one run of the runtime

| Part | Until now | After |
| --- | --- | --- |
| the tools | JSON schemas in the instruction | commands of the run, as `Branch.run(tools=...)` offers them |
| a call | an entry of `action_requests` in the answer | a command, or a native call where the model was made with `native_tools=True` |
| the answer | one JSON object | the run's output, `OUT{}`, validated by the form |
| an answer that does not fit | a new request, "reformat text into specified model" | the next turn of the same run, which says what was wrong |
| the record | the operation, a step for each request | the same; the model's turns are one step |

**What the model does in a turn, and what follows:**

- *Calls and an answer.* This is what `operate` asks for today. The calls are run, all of them are waited for, and the answer is returned
  with their results. The runtime by itself waits only for the calls an output points at and cancels the others, so `operate` accepts the
  output (`RunRequest.accept`) only once every call of the turn has ended.
- *An answer.* It is returned.
- *Calls and no answer.* The model reads the results and has another turn. Until now such a reply was a wrong answer.
- *Neither.* If the text holds a JSON object that fits the form, that is the answer. Many models answer in JSON whatever they are told, and
  the reader of `parse` takes such an answer today. Otherwise the model is told that it gave none and has another turn.

`RunRequest` gains the field that the last case needs:

```python
read: Callable[[str], dict[str, Any] | None] | None = None
# a turn with neither a command nor OUT{}: the outputs its text holds, by name, or None. They are
# validated and pass the hooks and `accept` as OUT{} does
```

**The bound is five turns.** Until now `operate` sent at most five requests: one, and four to repair it. A program that wants a model to
work through many calls has `run` and `ReAct`. After the fifth turn without an answer, `handle_validation` decides as today: the text of the
last turn as an `UnparsedResponse`, `None`, or the error, with the reason. The other bounds of a run apply as they do in `Branch.run`.

**What each argument means there:**

| Argument | On the run |
| --- | --- |
| `tools`, `actions` | which commands are offered; without `actions` none is |
| `invoke_actions=False` | the commands are offered, a call is kept and not run, and the result has it in `action_requests` |
| `action_strategy` | `concurrent`: the calls of one turn start together; `sequential`: one after the other, in the order asked. As today |
| `call_params` | the timeout, retries and concurrency of the calls, as today |
| `parse_model` | when given, an answer that does not fit goes to `parse` with that model, as today. When left out, the run asks its own model again |
| `skip_validation` | one plain chat, with the form shown as JSON; its text is returned |
| `middle` | takes the place of the run, with the arguments it is given today. What it returns is validated by the form |
| `tool_schemas`, `images`, `progression`, `sender`, `recipient`, `clear_messages` | as today |

**What the Branch records** is what `run` records: the instruction, each turn's text, and a request and a response for each call. The
instruction holds what the program wrote. The form and the tools are in the system part of that one request and are not repeated in every
later one, as they are today for as long as the instruction is in the history. An answer is kept as the JSON of the form, so a later turn, on
any model, reads a value and not the command language.

Each turn is told to `on_turn`. The gate, `authorize` and the hooks around a call are those of ADR-0159 D4, unchanged.

### D6: the other operations

- **`communicate`** with a form is the run of D5 without tools, with `num_parse_retries` in place of the bound: that many repairs and one,
  as today. Without a form it is a chat.
- **`parse`** reads the text first and asks no model when it fits, as today. Else it is a run whose input is the text and whose output is the
  form, with one turn more than `max_retries`, as today.
- **`ReAct`** keeps its rounds, its limits, the analyses it gives between them and its last answer. Each round calls `operate` and so
  runs as D5 says. Making one long run of the rounds would take away the analysis between them, which programs read.
- **`interpret`** has no form and does not change.
- **`chat(response_format=...)`** returns text and still shows the form as JSON.
- **`run`** does not change.

### D7: what leaves

| Name | Use instead |
| --- | --- |
| `lionagi.operations.operate.operative.Operative`, and `operative=` of `parse` | `Operable.create_model`; `response_format=` |
| `lionagi.operations.operate.step.Step` | `Operable`, with the fields of `lionagi.operations.fields` |
| `lionagi.operations.schema.Structure` | `JsonStructure`, which keeps the JSON form a chat shows and `parse` reads |

Each has a row in the guide, and a release of 1.x warns of it before the final 2.0.0 (ADR-0145 D3). The prompt that asked a model to
reformat a text leaves with `Operative`'s retry.

### D8: what is measured before `operate` changes

ADR-0159 rejected this change because nobody had measured how well models do under each form. So the change of step 3 does not land before
this comparison is on its pull request:

- **The tasks.** Eight with an answer that a program can check: a flat form, a nested one, a list of objects, numbers with bounds, a form with
  `reason`, one tool, two tools whose order does not matter, and an answer that needs what a tool returned.
- **The runs.** Each task five times, with the old form and with the new, on three models of different providers, one of them small. That is 40
  answers for each model and form.
- **What is counted.** Right answers, requests, tokens in and out, and turns that had to be repaired.
- **The bar.** Over all three models the new form has at least as many right answers as the old. On no model does it have more than two fewer
  of the 40. The eighth task is counted by itself as well, because the old form answers before it has seen a result.
- **If it is missed**, step 3 does not land. What failed is written here, and either the guidance is changed and all of it is run again, or
  D5 is withdrawn. Steps 1 and 2 stand without it.

The costs are reported and have no bar.

### D9: order

1. D1 and D2: one pair. The request a model is sent stays the same, byte for byte.
2. D3: narrowing, with the tool server.
3. D5, D6 and D7: `operate`, `communicate` and `parse` on the run, after D8.

## Required checks

- Step 1: the system prompt of an actor with the default commands and one of each kind of form, and the tools a command-line agent is served,
  are equal before and after. A form written as an `Operable` and the same one written as a class give the model the same text.
- `lionagi.runtime` has no `Spec` and no `Operable`, and `import lionagi` loads no module it did not load before.
- Step 2: a narrowed command, called with the field that was taken away, is refused in the command language, as a native call and over MCP, and
  the handler is not entered. Two runs at once, one with the whole command, each have their own form. A before hook sees the command's own
  class. A narrowing that leaves out a required field is refused before the row of the run is written.
- Step 3: the tests that `operate`, `communicate`, `parse` and `ReAct` have for their results and their errors pass. A test of the exact text of a
  request changes, and the pull request lists each. ADR-0159 D10 item 1 holds from then on for `chat` and `interpret` only.
- A call that is slower than the answer beside it is not cancelled, and its result is in `action_responses`.
- For each row of the table in D5, one test that fails when the argument is ignored.
- A Branch saved by 1.x, with instructions that hold a form and tool schemas, loads, and the next `operate` on it works.
- The live suite passes on every backend it covers.

## Consequences

- `Spec` means one thing in lionagi. A form that differs by the occasion is one declaration, narrowed where it is used.
- A tool call is made, checked and recorded in one way, whichever operation asked for it.
- **A prompt of `operate` is no longer that of 1.x.** A program that compares prompts, or has a cache keyed by them, sees a difference. The
  guide says so at its top.
- A model that calls a tool and waits for the result gets it. That answer can cost a turn more than it did.
- `operate` depends on how well a model writes the command language. D8 is there for this, and `read` keeps JSON as a way to answer.
- Undoing step 1 costs an edit in the runtime alone. Undoing step 3 after a release means changing every program's prompts a second time.

## Alternatives considered

- **Keep both pairs and rename the runtime's.** `Command` and `Commands` would end the confusion of P1 at the least cost. P2 stays: the pair that
  can narrow a form and the one that holds commands remain two things that a program has to connect itself.
- **Keep the runtime's pair and drop the one of `ln.types`.** A form is then always a class. It is the smallest runtime. `operate` puts `reason`,
  declared fields and action fields onto a caller's class at run time, and would need another way to do it, and a program that uses `Spec` and
  `Operable` today loses them.
- **Require a form to be an `Operable`.** One way to write a form. Pydantic classes are what programs have, and for a form that is fixed a class is
  shorter and its editor knows its fields.
- **Narrow with a list of field names on the profile.** Shorter for one case. It cannot give a narrower type or other words for a field, and it
  would be a second language for what `include` and `exclude` say.
- **Leave `operate` as it is.** ADR-0159 chose this for the first beta. Every change to calls, repairs or records is then made twice, and models that
  want to see a tool's result before they answer cannot.
- **Move `ReAct` onto one long run as well.** It is the runtime's own shape and would be the shorter code. It gives up the analysis of each round.
  DEFERRED until programs that read those analyses have another way to get them.
- **Give `operate` no JSON reader.** One form of answer, simpler to explain. A model that answers in JSON would then lose a turn every time, and the
  small ones do it most.
