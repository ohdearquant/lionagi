# ADR-0163: One `Spec` and `Operable`, and the operations on the runtime

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: operations
- **Date**: 2026-12-30
- **Relations**: builds on [ADR-0148](../004-actor/ADR-0148-the-actor-and-its-privileges.md), [ADR-0149](../005-run/ADR-0149-the-run.md) and
  [ADR-0158](../009-conversation/ADR-0158-branch-and-session-over-the-runtime.md); [ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md) says what each operation is for and
  how a flow runs them

## Context

A program asks a model for an answer in a form, and lets it call tools on the way. 1.x had two machines for this. The runtime offers tools as commands, validates an
output, tells the model what was wrong and asks again, all on one record. `operate` did each of these a second time: it asked for calls as fields of the JSON answer,
so a model answered before it had seen a result. And there were two pairs of classes with the names `Spec` and `Operable`, one of which declared what a pydantic class
declares.

## Decision

### D1: one pair, that of the runtime

A `Spec` is a pydantic class: a command an actor takes, or an output a run gives. An `Operable` is the table of them by name (ADR-0148). Both are in `lionagi.runtime`
and nowhere else. `from lionagi import Spec` fails, so that a program of 1.x learns of it at the import, and not later from a class that does something else.

- **Violated when**: a second class of either name is public, or `lionagi` exports one.
- **Tests**: `tests/conversation/test_answer.py`.

### D2: a field is declared with a pydantic class

`field_models=` of `operate` takes pydantic classes, and the answer has the fields of each beside those of the class in `response_format`:

```python
class Mood(BaseModel):
    mood: str = Field(description="one word")
    sure: float = Field(default=0.5, ge=0, le=1)


await branch.operate(
    instruction="...", response_format=Report, field_models=[Mood]
)
# a Report, with .mood and .sure beside its own fields
```

- The form may be a dict in place of a class. Its keys are the fields, each of any value, and what stands under a key tells the model what belongs there. The answer is
  then one dict, with the keys of the program and what was asked for beside them.
- The validators of an added class run on its fields.
- A field that `response_format` has itself stays as it is there, and the settings (`model_config`) of the answer are its own. With plain inheritance, an added class
  that forbids unknown keys would make the whole answer refuse them.
- What is no pydantic class is a `TypeError` before a model is called. So is a class that says something of itself as a whole, such as one with a `model_validator`,
  because its fields alone are taken.

- **Violated when**: a declared field loses its bound, default or validator, or an added class changes what the answer's own class takes.
- **Tests**: `tests/conversation/test_answer.py`.

### D3: a command with fewer fields is a class of its own

A profile names the commands a model may use, whole or not at all. To offer `delete` without its `force`, a program writes a second class and a second handler. The
class then says plainly what a model may write.

### D4: a task is given as `instruction=`, `guidance=` and `context=`

1.x also took one object with the whole task, `Instruct`, so that a model could write its next step: two ways to say one thing, and where both were given, one of them was
lost. `instruct=` has left, and is to an operation what any other word it does not declare is (D6). A message that is made already, an `Instruction`, can be given as
`instruction=`, except to `ReAct`, which puts the instruction into the prompts of its rounds. There an `Instruction`, and a dict with an `instruction` in it, is a
`TypeError` that says what to give: the first argument of 1.x was such an object. A model that plans the next step writes it in a class of the program's own, and the
program passes the fields by name. In a run with tools the model starts the next step itself, as a command.

`instruction` may be any JSON value, and one that is not text is shown to the model as YAML. To every operation but
`ReAct`, an empty one, `0` and `False` are no instruction.

- **Violated when**: an operation declares an argument that holds a whole task, or `ReAct` takes one in its `instruction`.
- **Tests**: `tests/conversation/test_rounds.py`, `tests/operations/test_arguments_of_react.py`, and the example in the
  [migration guide](../../migration/1.x-to-2.0.0-code.md).

### D5: `operate` is one run of the runtime

The tools are the commands of the run, or native calls where the model was made with `native_tools=True`. The answer is the output of the run, `OUT{}`, validated by its
class. What follows from a turn:

- *An answer.* It is returned, as an instance of the class given, with the reason, the declared fields and the calls beside its own where they were asked for.
- *Calls and an answer.* All the calls are waited for, and the answer is returned with their results in `action_responses`. The runtime by itself cancels a call that an
  output does not point at. The model is told that such an answer is taken before it has seen a result, and to answer in a later turn when it needs one.
- *Calls and no answer.* The model reads the results and has another turn.
- *Neither.* Text that holds a JSON object of the form is the answer (`RunRequest.read`), since many models answer in JSON whatever they are told. Otherwise the model is
  told what is missing or wrong, and has another turn.

**There are five turns at most**, those that call tools included: the one request and four repairs of 1.x. A `parse_model` has four of its own after them,
to read the last answer. Work that takes many calls is for `run` and `ReAct`. After the
last, `handle_validation` decides: the text as an `UnparsedResponse` with the reason, `None`, or the error. An answer that the model's output limit cut off is not asked
for again. A conversation that is over what the model may hold is an `InputTokenCapError`.

**A reason that was asked for has to be given.** Of a field that has a default the model is told that it may leave it out when it has nothing to say in it. In a round of
`ReAct`, which has its analysis, the reason is such a field.

What an argument means there:

| Argument | On the run |
| --- | --- |
| `tools`, `actions` | which commands are offered; without `actions` none is |
| `invoke_actions=False` | the commands are offered, a call is kept and not made, and the result has it in `action_requests` |
| `action_strategy` | `concurrent`: the calls of one turn start together; `sequential`: one after the other. An answer with a field of that name can only narrow it |
| `call_params` | the timeout, the retries and the concurrency of the calls |
| `parse_model` | an answer that does not fit goes to `parse` with that model, in place of another turn |
| `skip_validation` | one plain chat that is shown the form as JSON; its text is returned |
| `actions` with no form, reason or field | the first turn that calls a tool or says something is the last. It gives its calls and their results, or its text when it made none |

**The Branch records** what `run` records: the instruction, each turn's text, and a request and a response for each call. The form and the tools are in the system part of
that one request and are not repeated in later ones. An answer is kept as the JSON of its class, so a later turn, on any model, reads a value and not the command
language. Where the model wrote it otherwise, its own words are in the message's metadata, as `original_text`.

- **Violated when**: a call beside an answer is cancelled, an answer that does not fit is returned as one that does, or the model that was asked has a sixth turn.
- **Tests**: `tests/conversation/test_answering.py`, `tests/runtime/test_form.py`.

### D6: the other operations

- **`communicate`** with a form is that run without tools, with `num_parse_retries` + 1 repairs at most. When none fits it raises a `ValueError`, or does
  what the `handle_validation` in `fuzzy_match_kwargs` says. Without a form it is a chat, and `request_fields` picks the values of these keys out of its text.
- **`parse`** reads the text first and asks no model when it fits. Else it is a run whose input is the text, of `max_retries` + 1 turns. It adds no message to the Branch.
- **`ReAct`** keeps its rounds and gives the analysis between them, which programs read. Each round is an `operate`, and so is the last answer.
- **`chat(response_format=...)`** shows the form as JSON and returns text. The instruction writes the form itself, and a class has its schema and example made once.

**A number the program gives is the number used**: `num_parse_retries`, `max_retries` and `max_extensions` have defaults and no upper limit of lionagi's.

`lionagi/conversation` holds what a Branch, a Session and an iModel are, how one run is queued, opened and recorded, and `chat`.
`lionagi/operations` holds what else a Branch can be asked to do, one module each, and the flow of a Session. A method of `Branch` passes its arguments on by name.

A keyword that an operation does not declare is an option of its requests, whatever its name is, and lionagi has no list of those that left. So `middle=`, `interpret=` or
`instruct=` of 1.x goes to the provider, which refuses it or ignores it, and the [migration guide](../../migration/1.x-to-2.0.0-code.md) says so. `parse` and `act` take no
options, and Python refuses what they do not declare.

- **Violated when**: an operation has two implementations, a number given is lowered, or a word that an operation does not declare is
  dropped without an error.
- **Tests**: `tests/conversation/test_operations.py`, `tests/conversation/test_rounds.py`, `tests/test_imports.py`,
  `tests/operations/test_options_of_the_requests.py`, `tests/operations/test_parsing.py`, `tests/conversation/test_response_format_fence.py`.

### D8: what was measured

Eight tasks with an answer a program can check were each asked ten times, in the form of 1.x and in this one, of claude-haiku-5.5, gpt-6-luna and gemini-4-hydrogen
through OpenRouter, on 2026-12-31:

| | Form of 1.x | This form |
| --- | --- | --- |
| Right answers, of 240 | 208 | 234 |
| Right where a tool's result is needed, of 30 | 0 | 27 |
| claude-haiku-5.5 and gemini-4-hydrogen, each of 80 | 69 | 79 |
| gpt-6-luna, of 80 | 70 | 76 |
| Requests | 240 | 303 |
| Tokens in, tokens out | 137,379 and 50,479 | 128,613 and 45,693 |
| Turns repaired | 0 | 9 |

- It is the second run. In the first, gpt-6-luna had 64 right: it left out reasons, and it answered in the turn of the call. The guidance was changed for both, on these
  very tasks, so the table is no fresh test of it on others.
- gpt-6-luna still gave three wrong answers of ten where a result is needed. Telling a model to wait for it does not help every time.
- Two of the wrong answers in the form of 1.x and three in this one are the name of a country that the check did not take. Counted as right, it is 210 and 237.

### D9: a key of an answer is a field's by its words, not by its likeness

1.x matched the keys of a JSON answer to the fields by likeness (Jaro-Winkler, 0.85). Names that say the opposite are often more alike than a name and a misspelling of
it: `is_valid` got the value of `is_invalid`, `min_price` that of `max_price`, and no threshold separates these from `reponse` and `response`.

In an answer, given as JSON or in `OUT{}`, a key is a field's when the two differ in case and separators only, a separator being white space, an underscore or a hyphen.
`minPrice`, `Min Price` and `min-price` are `min_price`. A field with an `alias` goes by its alias, and one that is read from inside a key, by an
`AliasPath`, goes by that key. What is inside is not matched. Where the keys of two fields differ in no more than that, each has only its own.

- An answer does not fit when it leaves out a required field, or when it holds a key that is no field's and is like a field it leaves out (0.85), such as `can_shp` beside
  a `can_ship` with a default. The model is told both names and asked again, so a misspelling costs a turn.
- The same holds for two keys that are both one field's while neither is its name, such as `CAN_SHIP` and `canShip`. Beside the name itself, such a key is ignored.
- It holds for a key that may be either of two fields', such as `UserId` for `user_id` and `userid`, unless the answer has both of them.
- A key that is like no field left out is ignored. The keys inside a field's value are the business of its type.
- A class with `extra="allow"` keeps every key it has no field for, also one that is like a field.
- `request_fields` of `communicate` is read by the same rule. That call is not repeated, so a key that fits no field is left out of what it returns.
- A program that wants likeness asks for it: `similarity_threshold=` or `similarity_algo=` of `Branch.parse`, or the same in the `fuzzy_match_kwargs` of `communicate`.
  `operate` and `ReAct` have no such argument. Their text comes with `skip_validation=True`, which `ReAct` takes in `response_kwargs`, and can go to `parse`.

- **Violated when**: an operation called without these arguments gives a field the value of a key with other words, or takes an answer with a key like a field it leaves
  out.
- **Tests**: `tests/operations/test_keys_of_an_answer.py`.

### D10: a JSON schema is refused as `response_format`

A dict names the keys of the answer. So a schema would ask for an answer with the keys `type` and `properties`. `operate`, `communicate`, `parse` and `ReAct` refuse it
before a model is asked, where the dict can hardly be anything else:

- It has `$schema`, `$ref` or `$defs`, or a list under `allOf`, `anyOf` or `oneOf`.
- Its `type` is `object` or `array`, alone or in a list of types, and it has another word of a schema for these, such as `required` or `items`, whose value is not a text.
- It has no `type`, a dict under `properties` and a list under `required`.
- Its `type` is `json_schema` and it has a `json_schema`, or a dict under `schema`.
- Its `type` is `object`, `array` or `json_object`, or a list with one of the first two, and it has nothing else.

Any other dict names keys, also one with a key `type`. With `skip_validation=True` of `operate` and `communicate`, in `chat` and in `run` nobody
reads the keys, and a schema is shown to the model as it is.

- **Violated when**: one of the four asks a model with such a dict as its form and reads the answer, or another dict is refused as a schema.
- **Tests**: `tests/operations/test_keys_of_an_answer.py`.

## Consequences

- A call is made, checked and recorded in one way, whichever operation asked for it, and a model that waits for a result gets it. That can cost a turn more.
- A request of `operate` is not that of 1.x. A program that compares prompts, or has a cache keyed by them, sees a difference.
- `operate` depends on how well a model writes the command language. The JSON reader of D5 is there for one that does not.

## Alternatives considered

- **Keep the pair of `ln.types` and drop the runtime's.** Programs of 1.x would keep their imports. Each class would be wrapped to give it a name it has, and there would
  be two ways to write a form, one turned into the other before it is used.
- **Give `lionagi.Spec` the runtime's meaning.** The import would go on working, and the first call would fail with an error about something else.
- **Leave `operate` with calls in its JSON.** Every change to calls, repairs or records is then made twice, and a model cannot see a result before it answers.
- **Make `ReAct` one long run.** It would be the shorter code, and would give up the analysis of each round.
- **Give `operate` no JSON reader.** There would be one form of answer. A model that answers in JSON, as the small ones often do, would lose a turn every time.
- **Read a JSON schema into a class.** It is a feature of its own, and can be added without breaking D10.

## Amendment 5 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice.

- **Two limits have left.** `communicate` lowered a `num_parse_retries` over 5 to 5, and `ReAct` a `max_extensions` over 100 to 100, each with a warning. Both were of
  1.x, and no failure or outside rule stands behind either.
- **`Meta` of `lionagi.ln` and `lionagi.ln.types` has left**, a key and a value for the fields of D1's other pair, which nothing uses any more.
- **D7, D9 in its first meaning and the required checks have left**: the list of what goes, the order of the two changes and how they were to be compared with 1.x. The
  names are in the [migration guide](../../migration/1.x-to-2.0.0-code.md). D8 has the result without the bars it was held to, which it met.
- **The `TypeError` for an argument that left has left before this amendment**, and with it the list of their names. Amendments 1 and 4 asked for it. A 2.0 that no
  program has used yet does not carry the names of 1.x. What is lost is an early word to a program that was not changed.
- **Amendments 1 to 4 are in the decisions**: 1 in D6, 2 in D9 and D10, 3 with its D11 in D6, and 4 with its D12 in D4. Their text, and that of the first record, is in
  the [history of this file](https://github.com/ohdearquant/lionagi/commits/main/docs/adr/ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md).

## Amendment 6 (2027-01-01): one rule for the keys, however the answer is written

This answers a failure, which showed when the record was compared with the code. In D9 the rule was that of JSON alone. `OUT{}` and a class with an `alias` took a key as it was
written, so `canShip` or `can_shp` left `can_ship` at its default and no one was told. In D2 a dict as the form lost its keys when a reason, calls or declared fields were asked
for beside it. A key that may be either of two fields', and another writing of the key that a field is read from inside of, were lost in the same way. The price is a turn for a
misspelled key in `OUT{}`, as in JSON.
