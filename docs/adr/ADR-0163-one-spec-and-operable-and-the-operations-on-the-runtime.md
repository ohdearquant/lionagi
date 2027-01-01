# ADR-0163: One `Spec` and `Operable`, and the operations on the runtime

- **Status**: Accepted
- **Kind**: Aspirational
- **Implementation-status**: implemented; the branch `release/1.x` warns of the names in D7 and in Amendments 1 and 3,
  and a release of 1.x before the final 2.0.0 will warn of those in Amendment 4
- **Area**: operations
- **Date**: 2026-12-30
- **Relations**: amends [ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md) D1, D2, D3, D10 and Amendment 11,
  [ADR-0119](ADR-0119-deterministic-declaration-and-configuration-substrate.md) D5,
  [ADR-0162](ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md) D6 (the names `lionagi` exports) and
  [ADR-0022](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0022-composed-branch-operation-pipeline.md) D2; keeps
  [ADR-0148](ADR-0148-the-actor-and-its-privileges.md) C1 and C2 as they are

## Context

The facts below were read, and the small ones run, at commit `19c1796f370a49fc493c3cefdadf6de7bd0505a7`.

**P1. Two pairs of classes have one name.**

| | `lionagi.ln.types` | `lionagi.runtime` |
| --- | --- | --- |
| `Spec` | one field: a type, a name, a default, validators, words for the model | a pydantic class: a command, or an output |
| `Operable` | an ordered, immutable set of `Spec`s, which makes a pydantic class of all or some of them | the table of an actor's commands by name |
| used by | `field_models=` of `operate` and `ReAct`, `Operative`, `Step`, `Structure`; exported from `lionagi` | the actor, its profiles, the tool server of a command-line agent |

A reader who follows `Spec` from `operate` to the actor changes its meaning on the way.

**P2. The first pair declares what pydantic declares.** A field has a type, a default, validators and a description in both. The pair is
turned into a pydantic class before anything reads it, and nothing else is made of it: ADR-0159 Amendment 12 removed the adapters, of
which pydantic was the only one.

**P3. `operate` has a machine of its own under it.** The runtime offers tools as commands, validates an output, tells the model
what was wrong and asks again, and keeps all of it on one record. `operate` does each of these again: it asks for calls as JSON
fields of the answer (`action_required`, `action_requests`), reads them back, repairs a wrong answer with a prompt of its own that
shows the text again, and merges the results into the model it returns. ADR-0159 D3 kept this so that
a program sends what it sent in 1.x, and left the change to a record of its own. The maintainer has since decided that the calls a
program writes stay and that what is under them follows the runtime. This is that record.

**P4. Three classes build the same form.** `Step`, `Operative` and `Structure` each put `reason` and the three action fields into an
`Operable` of the first pair, and make a class for the request and one for the response.

| Concern | Decision |
| --- | --- |
| Which pair stays | D1: that of `lionagi.runtime`; the one of `lionagi.ln.types` goes |
| Declaring a field of an answer | D2: with a pydantic class, in `field_models=` too |
| A command with fewer fields | D3: a class of its own; the runtime gains nothing for it |
| What a program writes | D4: `operate`, `ReAct`, `communicate`, `parse` and `run` stay, with three exceptions named there |
| How `operate` works | D5: one run of the runtime, with tools as commands and the answer as its output |
| The other operations | D6: `communicate` and `parse` on the same run; `ReAct` keeps its rounds |
| What leaves | D7: the pair of `ln.types`, `Operative`, `Step` and `Structure` |
| Whether models do as well | D8: measured before it lands, against a bar set here |
| Order | D9: two changes |

Out of scope:

- `Session.flow`, the builder and `Graph`. The maintainer has said that the idea of a graph has moved on from lionagi to another project.
  Whether the class `Graph` leaves, and what the flow keeps in its place, is another record.
- Where `lionagi.operations` and `lionagi.protocols` live in the end. **Amendment 1** answers it for `lionagi.operations`.
- The command language (ADR-0151) and the prompts of the runtime.

## Decision

### D1: one pair, that of the runtime

A `Spec` is a pydantic class: a command an actor takes, or an output a run gives. An `Operable` is the table of them by name. Both stay in
`lionagi.runtime` with the meaning ADR-0148 C1 and C2 give them. Keeping them changes nothing in the runtime, the backends or the handlers. The one
addition this record makes there is `RunRequest.read`, and it belongs to D5.

`Spec`, `Operable` and `CommonMeta` of `lionagi.ln.types` leave, with the module that makes a pydantic class of them. The sentinels, `Params`,
`DataClass`, `Meta`, `ModelConfig` and `Enum` of that package stay.

`lionagi.Spec` and `lionagi.Operable` leave as well. They do not come to mean the runtime's pair: a program from 1.x that imports the name
should fail at the import, and not later with a class that does something else. `lionagi.runtime.Spec` and `lionagi.runtime.Operable` are the
way to the pair that stays.

### D2: a field is declared with a pydantic class

`field_models=` of `operate` and `ReAct` takes pydantic classes. The fields of each are added to the answer:

```python
class Mood(BaseModel):
    mood: str = Field(description="one word")
    sure: float = Field(default=0.5, ge=0, le=1)


await branch.operate(
    instruction="...", response_format=Report, field_models=[Mood]
)
# a Report, with .mood and .sure beside its own fields
```

- The validators of an added class run on its fields.
- A field that `response_format` has itself stays as it is there, as today.
- The settings (`model_config`) of the answer are those of `response_format`. Those of an added class are not taken over: with plain
  inheritance an added class that forbids unknown keys would make the whole answer refuse them.
- Anything that is no pydantic class is a `TypeError` before a model is called, as today. The error says what to write.
- What `reason=` and `actions=` add is declared the same way. `lionagi.operations.fields` keeps the forms (`Reason`,
  `ActionRequestModel`, `ActionResponseModel`; `Instruct` leaves, Amendment 4). `get_default_field` and the constants made with it leave, because what they return is a
  `Spec` of the pair that goes.

### D3: a command with fewer fields is a class of its own

A profile names the commands a model may use, whole or not at all. To offer `delete` without its `force`, a program writes a second class and a
second handler. This stays. No program has asked for more, and a class says plainly what a model may write.

### D4: what a program writes stays

`operate(instruction=, guidance=, context=, ...)`, `ReAct`, `communicate`, `parse` and `run` keep the arguments they have, what they return
and what they raise. `Branch.operate` returns an instance of the class given as `response_format`, with `reason`, the declared fields and
the action fields beside its own when they were asked for.

Three things are excepted, and `instruct=` (Amendment 4). Each has a row in the guide, and a release of 1.x warns of it first (D7):

| Argument | In 1.x | In 2.0 |
| --- | --- | --- |
| `field_models=` | `Spec`s | pydantic classes (D2) |
| `operative=` of `parse` | an `Operative` | leaves; `response_format=` |
| `response_format=` with an `Operable` | the text of the reply is returned | a `TypeError`; the reader for it went to 1.x with the hub |

`action_required`, `action_requests` and `action_responses` are no longer asked of the model once D5 holds. They are filled from the calls it
made.

### D5: `operate` is one run of the runtime

| Part | Until now | After |
| --- | --- | --- |
| the tools | JSON schemas in the instruction | commands of the run, as `Branch.run(tools=...)` offers them |
| a call | an entry of `action_requests` in the answer | a command, or a native call where the model was made with `native_tools=True` |
| the answer | one JSON object | the run's output, `OUT{}`, validated by its class |
| an answer that does not fit | a new request, "reformat text into specified model" | the next turn of the same run, which says what was wrong |
| the record | the operation, a step for each request | the same; the model's turns are one step |

**What the model does in a turn, and what follows:**

- *Calls and an answer.* This is what `operate` asks for today. The calls are run, all of them are waited for, and the answer is returned
  with their results. The runtime by itself waits only for the calls an output points at and cancels the others, so `operate` accepts the
  output (`RunRequest.accept`) only once every call of the turn has ended. The model is told that such an answer is taken before it has
  seen a result, and to answer in a later turn when it needs one.
- *An answer.* It is returned.
- *Calls and no answer.* The model reads the results and has another turn. Until now such a reply was a wrong answer.
- *Neither.* If the text holds a JSON object that fits the class, that is the answer. Many models answer in JSON whatever they are told, and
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

**A reason that was asked for has to be given.** With `reason=True` an answer of `operate` without one does not fit. Of a field that has a
default the model is told that it may leave it out when it has nothing to say in it. A round of `ReAct` has its analysis, and the reason it
asks for beside that is such a field.

**What each argument means there:**

| Argument | On the run |
| --- | --- |
| `tools`, `actions` | which commands are offered; without `actions` none is |
| `invoke_actions=False` | the commands are offered, a call is kept and not run, and the result has it in `action_requests` |
| `action_strategy` | `concurrent`: the calls of one turn start together; `sequential`: one after the other, in the order asked. As today |
| `call_params` | the timeout, retries and concurrency of the calls, as today |
| `parse_model` | when given, an answer that does not fit goes to `parse` with that model, as today. When left out, the run asks its own model again |
| `skip_validation` | one plain chat, with the form shown as JSON; its text is returned |
| `middle` | leaves (Amendment 1) |
| `tool_schemas`, `images`, `progression`, `sender`, `recipient`, `clear_messages` | as today |

**What the Branch records** is what `run` records: the instruction, each turn's text, and a request and a response for each call. The
instruction holds what the program wrote. The form and the tools are in the system part of that one request and are not repeated in every
later one, as they are today for as long as the instruction is in the history. An answer is kept as the JSON of its class, so a later turn, on
any model, reads a value and not the command language.

Each turn is told to `on_turn`. The hooks around a call and around a request, `before`, `after` and `before_model`, are those of
[ADR-0161](ADR-0161-hooks-and-events-of-a-session.md) and do not change.

### D6: the other operations

- **`communicate`** with a form is the run of D5 without tools, with `num_parse_retries` in place of the bound: that many repairs and one,
  as today. Without a form it is a chat.
- **`parse`** reads the text first and asks no model when it fits, as today. Else it is a run whose input is the text and whose output is the
  class, with one turn more than `max_retries`, as today.
- **`ReAct`** keeps its rounds, its limits, the analyses it gives between them and its last answer. Each round calls `operate` and so
  runs as D5 says. Making one long run of the rounds would take away the analysis between them, which programs read.
- **`interpret`** leaves (Amendment 1).
- **`chat(response_format=...)`** returns text and still shows the form as JSON.
- **`run`** does not change.

### D7: what leaves

| Name | Use instead |
| --- | --- |
| `Spec` of `lionagi` and `lionagi.ln.types`, `CommonMeta` | a pydantic class with the field, and pydantic's `Field` |
| `Operable` of `lionagi` and `lionagi.ln.types` | a pydantic class, or `pydantic.create_model` for one made while the program runs |
| `get_default_field` and the field constants of `lionagi.operations.fields` | the forms of the same module |
| `lionagi.operations.operate.operative.Operative`, and `operative=` of `parse` | a pydantic class; `response_format=` |
| `lionagi.operations.operate.step.Step` | `operate(reason=, actions=, field_models=)` |
| `lionagi.operations.schema.Structure` | a pydantic class as `response_format=`; `JsonStructure` leaves too (Amendment 3) |

Amendment 1 adds to this list. Each has a row in the guide, and a release of 1.x warns of it before the final 2.0.0 (ADR-0145 D3). The prompt that asked a model to
reformat a text leaves with D5.

### D8: what is measured before `operate` changes

ADR-0159 rejected this change because nobody had measured how well models do under each form. So the change of step 2 does not land before
this comparison is on its pull request:

- **The tasks.** Eight with an answer that a program can check: a flat form, a nested one, a list of objects, numbers with bounds, a form with
  `reason`, one tool, two tools whose order does not matter, and an answer that needs what a tool returned.
- **The runs.** Each task ten times, with the old form and with the new, in the same order for both, on three models of different providers,
  one of them small. That is 80 answers for each model and form.
- **What is counted.** Right answers, requests, tokens in and out, and turns that had to be repaired.
- **The bar.** Over all three models the new form has at least as many right answers as the old. On no model does it have more than four fewer
  of the 80. The eighth task has a bar of its own, because the old form answers it before it has seen a result and this is what the change
  is for: over the three models, 30 runs, the new form has at least as many right answers to it as the old. All three have to hold.
- **A miss by one or two answers** is within chance and is run again once, with twenty of each task in both forms: that one model if the miss
  is on a model, all three if it is in the total or on the eighth task. The new runs take the place of the old ones, and all three bars are
  judged again. The total has at least as many right answers as the old form. A model that was run again has no more than eight fewer of its
  160. The eighth task has at least as many as the old form over the three models, which is 60 runs when all three were run again. A gain
  elsewhere does not make up for a miss on any of them. There is no third run.
- **If it is missed**, step 2 does not land. What failed is written here, and either the guidance is changed and all of it is run again, or
  D5 is withdrawn. Step 1 stands without it.

The costs are reported and have no bar.

**The first run missed the bar** on 2026-12-31. The models were claude-haiku-5.5, gpt-6-luna and gemini-4-hydrogen, all through OpenRouter.
No answer was lost to an error.

| | Old form | New form |
| --- | --- | --- |
| Right answers, of 240 | 208 | 222 |
| Right where a result is needed, of 30 | 0 | 24 |
| claude-haiku-5.5, of 80 | 69 | 79 |
| gemini-4-hydrogen, of 80 | 69 | 79 |
| gpt-6-luna, of 80 | 70 | 64 |
| Requests | 240 | 287 |
| Tokens in, tokens out | 137,379 and 49,446 | 112,863 and 42,823 |
| Turns repaired | 0 | 5 |

gpt-6-luna has six fewer, where four are allowed. It failed in two ways:

- It left out the `reason` in all ten answers of that task, each with the right total. The guidance said that a field with a default is not
  required, and `reason` had one. The old form showed an example with every field in it.
- It gave six wrong answers of ten where a result is needed. In five it wrote a total of 0 in the turn of the call, and in one it made no
  call. The guidance said that a call beside an answer is made too, and not that the answer is then final.

So the guidance was changed as D5 says now, in both places, and all of it was run again.

**The second run holds every bar**, on the same day, with the same models and the same eight tasks. The guidance was changed after the first run on
these very tasks, so this run shows that the two failures are mended. It is no fresh test of the guidance on tasks it was not written for.

| | Old form | New form |
| --- | --- | --- |
| Right answers, of 240 | 208 | 234 |
| Right where a result is needed, of 30 | 0 | 27 |
| claude-haiku-5.5, of 80 | 69 | 79 |
| gemini-4-hydrogen, of 80 | 69 | 79 |
| gpt-6-luna, of 80 | 70 | 76 |
| Requests | 240 | 303 |
| Tokens in, tokens out | 137,379 and 50,479 | 128,613 and 45,693 |
| Turns repaired | 0 | 9 |

What was still wrong, and what was repaired:

- gpt-6-luna gave three wrong answers of ten where a result is needed: two of 0 in the turn of the call, and one without a call. Telling the model
  does not keep it from that every time.
- The other three wrong answers are one task, asked of each model: the country of Prague. All three wrote "Czech Republic", which the check did not
  take, and it refused the same name twice in the old form. The tables count as the check did then. It takes both names now, and with that the second run
  has 210 right answers in the old form and 237 in the new one.
- All nine repairs are of gpt-6-luna, and none was for a field left out. In four it gave two values one name. In four it wrote the parts of its reason as
  values of their own. In one it wrote its calls in square brackets. The next turn was right each time.

### D9: order

1. D1, D2 and D7: one pair, and the names that leave. The request a model is sent stays the same, byte for byte.
2. D5 and D6: `operate`, `communicate` and `parse` on the run, after D8.

## Required checks

- Step 1: what `operate`, `ReAct`, `communicate` and `parse` send a model is equal before and after, for a plain form, `reason=`, `actions=`, an
  added field and the intermediate answers of `ReAct`. An added class with a default, a bound and a validator gives the model the
  same text as the `Spec` that said the same.
- An added class that forbids unknown keys does not make the answer refuse them, and a field that `response_format` has as well keeps its
  default from there.
- `from lionagi import Spec` fails, and `import lionagi` loads no module it did not load before.
- Step 2: the tests that `operate`, `communicate`, `parse` and `ReAct` have for their results and their errors pass. A test of the exact text of a
  request changes, and the pull request lists each. ADR-0159 D10 item 1 holds from then on for `chat` only.
- A call that is slower than the answer beside it is not cancelled, and its result is in `action_responses`.
- For each row of the table in D5, one test that fails when the argument is ignored.
- A Branch saved by 1.x, with instructions that hold a form and tool schemas, loads, and the next `operate` on it works.
- The live suite passes on every backend it covers.

## Consequences

- `Spec` means one thing in lionagi, and there is one way to declare a form: a pydantic class.
- **A program that uses `Spec` or `Operable` of 1.x has to write a class instead.** It fails at the import, and the guide
  shows each case.
- A tool call is made, checked and recorded in one way, whichever operation asked for it.
- **A prompt of `operate` is no longer that of 1.x.** A program that compares prompts, or has a cache keyed by them, sees a difference. The
  guide says so at its top.
- A model that calls a tool and waits for the result gets it. That answer can cost a turn more than it did.
- `operate` depends on how well a model writes the command language. D8 is there for this, and `read` keeps JSON as a way to answer.
- Undoing step 1 before a release costs a revert. Undoing step 2 after a release means changing every program's prompts a second time.

## Alternatives considered

- **Keep the pair of `ln.types` and drop the runtime's.** Programs of 1.x keep their imports, and a form can be narrowed with
  `create_model(exclude={"force"})`. The runtime would then wrap every class in a `Spec` to give it a name it already has, and there would be two
  ways to write a form, one of which is turned into the other before it is used.
- **Keep both pairs and rename one.** It ends the confusion of P1 at the least cost. P2 stays: a second way to declare a field, kept for no
  other reader.
- **Give `lionagi.Spec` the runtime's meaning.** The import would go on working and the first call would fail, with an error about something else.
- **Leave `operate` as it is.** ADR-0159 chose this for the first beta. Every change to calls, repairs or records is then made twice, and models that
  want to see a tool's result before they answer cannot.
- **Move `ReAct` onto one long run as well.** It is the runtime's own shape and would be the shorter code. It gives up the analysis of each round.
  DEFERRED until programs that read those analyses have another way to get them.
- **Give `operate` no JSON reader.** One form of answer, simpler to explain. A model that answers in JSON would then lose a turn every time, and the
  small ones do it most.

## Amendment 1 (2026-12-31): one file for each operation, and `middle` and `interpret` leave

**What was there.** `conversation` and `operations` both held the operations of a Branch. `conversation/_run.py`, `_answering.py` and
`_flow.py` ran a model, read an answer and ran a flow, beside functions of `operations` that called them. Each operation was a package with one
module in it, and a call went from the Branch to a function that packed its arguments into a class, to a second function that took them
out again. `ReAct` had a second version under it.

**A1. Two packages, one question each.**

| Package | Holds |
| --- | --- |
| `lionagi/conversation` | what a Branch, a Session and an iModel are, and how one run is queued, opened and recorded. `chat` is here, since it is that and nothing more |
| `lionagi/operations` | what a Branch can be asked to do, one module each: `run`, `communicate`, `operate`, `parse`, `react`, `act`, and `flow` for a Session |

A method of `Branch` or `Session` passes its arguments on by name. In `operations` a module whose name starts with an
underscore is for the others there. `fields`, `types`, `node` and `builder` hold names a program uses.

- **Violated when**: a module of `conversation` holds what only one operation does, or an operation has two implementations.
- **Tests**: `tests/conversation/test_imports.py`, `tests/conversation/test_operations.py`.

**A2. `middle=` leaves.** It let a program put a function in the place of the model's turn, for a language that is now the runtime's own.
Nothing in lionagi passes one. A program calls its function itself, with the Branch.

**A3. `interpret` leaves, and `interpret=` of `ReAct` with its five other arguments.** It was one `chat` with a fixed prompt of lionagi's, and a
program writes that prompt better, for its own case.

- **Violated when**: an operation takes one of these arguments with a value, or passes it to a provider. It is a `TypeError` that names
  the argument, and says what to do where the operation takes options.
- **Tests**: `tests/conversation/test_rounds.py`, `tests/conversation/test_operations.py`, `tests/operations/test_options_of_the_requests.py`.

**A4. What else leaves with them.**

| Name | Use instead |
| --- | --- |
| `ChatParam`, `ParseParam`, `ActionParam`, `InterpretParam`, `MorphParam`, `Middle` | the arguments of the method |
| the `prepare_` functions, `ReAct_v1`, `handle_field_models` | the method of the Branch |
| `Branch.aclone` | `Branch.clone` |
| `registry` and `shutdown` of `Branch.mdls` | `chat_model`, `parse_model` |
| `include_request_options=`, `include_processor_config=` of `Branch.to_dict` | leave them out; on the new runtime they had no effect |
| the modules under the package of each operation, such as `lionagi.operations.operate.operate` | `lionagi.operations.operate` |

Each has a row in the guide, and a release of 1.x warns of it before the final 2.0.0 (ADR-0145 D3).

**What a model is sent does not change.** 317 calls of the operations were recorded before and after, with what each sent, returned, raised and
kept. 305 are equal. The other twelve are meant:

- `communicate` no longer empties the `fuzzy_match_kwargs` it was given, and takes an `include_token_usage_to_model` that asks for nothing.
- `parse` takes an instance as `response_format` and gives what its class gives.
- `operate` takes an instruction that is not a text.
- A dict as the form keeps `handle_validation=`, which gave the text back whatever it said.
- A `parse_model=` given to `operate` is used when a reason, a field or actions are asked for as well. Without one the run asks its own
  model again (D5), and not the Branch's `parse_model`, which such a call asked until now.
- The record of a `ReActStream` with `verbose=True` holds the answer, and not the text printed of it.

An argument that left is refused in one wording by every operation that takes options of the request. `parse` and `act` take none, so
Python refuses what they do not declare. One given with a value that asks for nothing, such as None or False, is left out and not refused,
where `operate` and `communicate` refused some of those. `ReAct`, `communicate`, `chat` and `run` refuse some that they
passed to the provider until now. Any other keyword that a method does not declare is an option of its requests, also one with the name of
an argument of another operation. `ReAct` and `ReActStream` take `action_strategy=`, which only `ReAct_v1` had.

## Amendment 2 (2026-12-31): a key of an answer is a field's by its words, not by its likeness

**What was there.** The JSON of an answer was matched to the fields of its form by likeness (Jaro-Winkler, 0.85), as in 1.x. Two names that say
the opposite are often more alike than a name and a misspelling of it. Of 26 pairs tried, these gave the field the value of the other key, without
an error: `is_valid` and `is_invalid`, `allowed` and `disallowed`, `can_ship` and `cannot_ship`, `min_price` and `max_price`, `total_input` and
`total_output`. The threshold cannot separate them from `reponse`, which scores 0.89 against `response`.

**D9. By default a key is a field's when the two differ in case and separators only.** `minPrice`, `Min Price` and `min-price` are `min_price`. A
separator is a space, an underscore or a hyphen: any other mark makes another key. A key that is not a field's gives no field its value.

- An answer does not fit when a required field is missing. It does not fit either when it holds a key that is no field's and is like a field it leaves
  out (0.85): `can_shp` beside a `can_ship` that has a default, or in a dict form, whose missing keys would be None. The model is told both names and
  asked again (D5). So a misspelled key costs a turn, where the value of it was lost or a wrong one taken without a word.
- A key that is like no field left out is ignored, and a class with `extra="allow"` keeps it, as pydantic has it. The keys inside a field's value are
  the business of its own type.
- `request_fields` of `communicate` is read by the same rule. That call is not repeated, so a key that fits no field is left out of what it returns.

A program that wants likeness says so: `similarity_threshold=` or `similarity_algo=` of `Branch.parse`, or the same in the `fuzzy_match_kwargs` of
`communicate`. `operate` and `ReAct` take no such argument, as in 1.x, so they have no way back to likeness: a program that needs it there takes
the text with `skip_validation=True` and gives it to `parse`. `fuzzy_match_keys` and `FuzzyMatchKeysParams` of `lionagi.ln` are as they were.

When the last answer still holds such a key, it is treated as any other that does not fit: `handle_validation` of `operate` and `parse` decides, and
`ReAct` gives its text. Where that is an error it is an `ExtractionError`, and `SchemaRejectedError` is for what pydantic refused. Both are a
`ParseError`, which is the one to catch. `communicate` raises a `ValueError`, as it did.

- **Violated when**: an operation called without these arguments gives a field the value of a key with other words, or takes an answer that holds a
  key like a field it leaves out.
- **Tests**: `tests/operations/test_keys_of_an_answer.py`.

**D10. A JSON schema is refused as `response_format`** by `operate`, `communicate`, `parse` and `ReAct`, before a model is asked. A dict names the
keys of the answer, so a schema asked for an answer with the keys `type` and `properties`, and gave back a None for each.

A dict is taken for a schema when one of these holds. Any other dict names keys, also one with a key called `type`.

- It has `$schema`, `$ref` or `$defs`, or a list under `allOf`, `anyOf` or `oneOf`.
- Its `type` is `object` or `array`, and it has another word of a schema for these, such as `required` or `items`, whose value is not a text.
  A list of types that has one of the two, such as `["object", "null"]`, counts as it.
- It has no `type`, a dict under `properties` and a list under `required`.
- Its `type` is `json_schema` and it has a `json_schema`, or a dict under `schema`.
- Its `type` is `object`, `array` or `json_object`, and it has nothing else.

With `skip_validation=True` nobody reads the keys, so a schema is shown to the model as it is.

- **Violated when**: one of these takes such a dict and asks a model, or refuses another dict as a schema.
- **Tests**: `tests/operations/test_keys_of_an_answer.py`.

**Rejected**: a higher threshold, since no value separates the pairs above; reading a JSON schema into a class, which is a feature of its own and can
be added without breaking this.

## Amendment 3 (2026-12-31): `JsonStructure` leaves

**What was there.** D7 kept `JsonStructure` of `lionagi.operations.schema` for two things: the JSON form a chat shows, and reading it for `parse`. Since
Amendment 1 `parse` reads with a module of its own, and only the instruction of a chat made one, to write two entries of its text. For that,
`lionagi.protocols` imported from `lionagi.operations`, which stands on it, and each message held a second object that had to be rebuilt whenever it
was copied or loaded.

**D11. The instruction writes the form itself.** `JsonStructure` leaves with the module `lionagi.operations.schema`, and so does `structure=` of
`InstructionContent`. What a model is sent stays the same, byte for byte. The schema and the example of a class are made once for the class, where each
message made them again. A form assigned to a message that was made already is the one shown, where the first one stayed.

`Branch.token_budget` counted the fields of a message as Python prints them, the one for the structure included. It counts the text a model is shown, as
its documentation said.

| Name | Use instead |
| --- | --- |
| `JsonStructure`, `structure=` of `InstructionContent` | `response_format=` with a pydantic class; `message.rendered` has the text, and `Branch.parse` reads an answer |

It has a row in the guide, and a release of 1.x warns of it before the final 2.0.0 (ADR-0145 D3).

Five base classes of the private module `lionagi.protocols._concepts` that no code used leave too: `Observer`, `Manager`, `Sendable`, `Collective` and
`Ordering`. A message is an `Element`, where ADR-0006 D1 and D6 made it `Sendable` also.

- **Violated when**: a module of `lionagi.protocols` imports from `lionagi.operations`, or the text shown for a form differs from that of 1.x.
- **Tests**: `tests/conversation/test_imports.py`, `tests/protocols/messages/test_response_format_fence.py`, `tests/conversation/test_state.py`.

## Amendment 4 (2027-01-01): `instruct=` and `Instruct` leave

**What was there.** `operate`, `ReAct` and `ReActStream` took a task in two ways: as `instruction=`, `guidance=` and `context=`, or as one `Instruct`
with the same three in it. The object was there so that a model could write the next step as one and the program could hand it on. The two ways did not
agree. `operate` read the object and nothing beside it, and `ReAct` let what stood beside it win. A flow adds the results of earlier operations to
`context`, so with an object `operate` lost those results, and `ReAct` lost the context in the object.

**D12. A task is given as `instruction=`, `guidance=` and `context=`, and in no other way.** A model that plans the next step writes it in a class of the
program's own, with the fields that program needs, and the program passes them by name. In a run with tools the model starts the next step itself, as a
command. `instruction` may be any JSON value, and each operation shows the model one that is not text as YAML. `ReAct` refuses an object that holds
`instruction`, which is how 1.x took a whole task.

| Name | Use instead |
| --- | --- |
| `instruct=` of `operate`, `ReAct`, `ReActStream` | `instruction=`, `guidance=`, `context=`; for `operate` also `reason=`, `actions=` and `action_strategy=` |
| `Instruct` of `lionagi.operations.fields` | a pydantic class of your own |
| `validate_boolean_field`, `validate_nullable_jsonvalue_field`, `validate_boolean` of `lionagi.libs.validate`, which only `Instruct` used | a field of type `bool` or `JsonValue` |

Each has a row in the guide, and a release of 1.x warns of it before the final 2.0.0 (ADR-0145 D3). What a model is sent for a task given by name does not
change. ADR-0022 describes `Instruct` as 1.x has it.

- **Violated when**: an operation takes a task in an object, or passes `instruct` to a provider. It is a `TypeError` that says what to give.
- **Tests**: `tests/conversation/test_rounds.py`, `tests/operations/test_arguments_of_react.py`, and the example in the guide.

**Rejected**: one rule for the object and what stands beside it. It would mend the flow, and leave two ways to say one thing.
