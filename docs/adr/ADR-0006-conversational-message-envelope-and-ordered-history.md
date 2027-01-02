# ADR-0006: Conversational message envelope and ordered history

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: messages-context
- **Date**: 2026-07-09
- **Relations**: a message is an `Element` of [ADR-0001](ADR-0001-element-identity-and-polymorphic-serialization-envelope.md). Which object holds the
  messages of a Branch and their order is in [ADR-0162](ADR-0162-the-data-classes-and-what-leaves-with-the-old-machinery.md) D2 and D3, and what a request is made of them in
  [ADR-0158](ADR-0158-branch-and-session-over-the-runtime.md) D2 and D3. The text of 2026 is
  [this file before 2027-01-01](https://github.com/ohdearquant/lionagi/blob/e6b6d6e0e61b461954276df052ea0badc7b4b68a/docs/adr/ADR-0006-conversational-message-envelope-and-ordered-history.md)

## Context

A conversation is kept, read by the program, edited, saved and shown to a model again. What is said in it is of five kinds: the system message, what the user asks, what the model
answers, a call of a tool and the result of that call. Three things follow from that.

- **The kinds hold different things.** An instruction has a context, images and the form of its answer. A result has an output and the call it is of. One record with a role and a
  text would lose what a program wants to read again.
- **A record can contradict itself** when its role is a value beside its content. What says `assistant` and holds an instruction has no right place in a request.
- **A call and its result are not always neighbours.** Calls run at once, and a program shows a model a part of the conversation.

## Decision

### D1: each kind of message is a class, and the class says the role

| class | role | its content |
|---|---|---|
| `System` | `system` | `system_message`, `system_datetime` |
| `Instruction` | `user` | `instruction`, `guidance`, `prompt_context`, `plain_content`, `tool_schemas`, `response_format`, `images`, `image_detail` |
| `AssistantResponse` | `assistant` | `assistant_response` |
| `ActionRequest` | `action` | `function`, `arguments`, `action_response_id` |
| `ActionResponse` | `action` | `function`, `arguments`, `output`, `error`, `action_request_id` |

Each is a `Message`, which has the id, the time and the metadata of an `Element`, and `content`, `sender`, `recipient` and `channel`. `RoledMessage` is another name of `Message`.

- **The role is no field.** It is written when a message is saved. Given a role that is not the one of the class, a message is an error that says which class to use. So `{"role":
  "user", "content": "..."}`, as a provider has it, is refused. Before, the role was left out, and what came of it was a message that no model is shown.
- **`sender` and `recipient`** are a role, an id, or any other text, such as a name. In `update`, an object that has an id stands for it. Left out they are `unset`, and `None` stays `None`. A
  `System` is from `system` to `assistant` and an `AssistantResponse` is to `user` unless they say otherwise. lionagi delivers nothing by them (ADR-0162 D5).
- **`channel`** is a text for the program. lionagi reads it nowhere.
- A program can have a class of its own under `Message`, with a `_role`. Its content may be anything, and is shown by its `rendered`, or else by its text.

- **Violated when**: a message has another role than its class, or a role that was given is dropped without an error.
- **Tests**: `tests/protocols/messages/test_message.py`, `tests/protocols/messages/test_system.py`, `tests/protocols/messages/test_assistant_response.py`.

### D2: the content has fields, and a name it does not have is an error

The content of the five classes is given as an object of its class, as a dict, or as `None` for an empty one.

- **A name that is no field is an error** that lists the fields, in a new message and in `update`. Before, `{"instrucion": "..."}` was an empty instruction, and the model was
  asked nothing. Two names are read beside the fields: `context` for `prompt_context`, and `action_request` or `action_response` around a call, as early records have it.
- **Saved data is read all the same.** Early releases of 1.x saved names that the content does not have any more. They are in the metadata of the loaded message, under
  `content_1x`.
- **`response_format`** is a Pydantic class, an object of one, or a dict. It is not saved with a message: a class is no data, and a past instruction is shown without its form.
- **The arguments of a call** are a dict, an object with fields, or the JSON text of an object, which is how some models write them. A list of one of these is that one, and a
  list of more is an error.
- **The content has its own lists and dicts.** What the program changes afterwards in what it gave does not reach the message. Objects of other classes are shared, but for the
  arguments an `ActionRequest` is given in a dict, which are copied whole.
- **`update`** gives a message another sender or recipient, unless it is `None`, and new values for the fields it names. It leaves the others as they are. **`clone`** gives a new
  message, with its own id and time, and the id of the first in `metadata["clone_from"]`.
- A field that is set directly is not checked, as in ADR-0001 D1.

- **Violated when**: a name or a form that is given is dropped without an error, or an update or a clone loses a field.
- **Tests**: `tests/protocols/messages/test_message.py`, `tests/protocols/messages/test_instruction.py`, `tests/protocols/messages/test_action_messages.py`.

### D3: a call and its result name each other

`ActionResponse.answering(request, output)` makes the result of a call. It has the function, the arguments and the id of the request, and the request is given the id of the
result. Nothing is inferred from the order of the messages. A result that was made without it names no call unless the program sets the id.

The clone of a Branch has new messages, and their ids point to each other, as those of the first do.

- **Violated when**: a call that ran has a result that does not name it, or the calls of a cloned Branch name the messages of the first.
- **Tests**: `tests/protocols/messages/test_action_messages.py`, `tests/conversation/test_saved.py`.

### D4: a message is shown in one way, and an unread one is shown nowhere

`message.rendered` is what a model is shown of a message, and `message.chat_msg` the same with its role. It is a text, or for an instruction with images a list of parts: one
`text`, then an `image_url` for each image. What cannot be rendered raises its error.

- **An instruction** is shown as YAML, with the parts that say something in this order: guidance, instruction, context, tools, the schema of the answer and an example of it.
  `plain_content` stands in place of all of these. **What is empty inside a part is shown**: that a list of errors is empty, or that a field is `None`, is a thing the program said,
  and often the answer to what is asked. A part says nothing, and is left out, when it is empty itself, and the context also when each of its entries is.
- **A call** is its function and its arguments. **A result** is those, with the output, also an empty one, and the error of a call that failed. A call that failed and gave
  no output shows its error alone.
- **A system message** is its text, with `System Time: ...` before it when it has a time. `True` is the present, in UTC and to the minute.
- **An image** is a web address, a `data:` address, or base64 text, which is sent as the PNG, GIF, WebP or else JPEG it is. A `data:` address is of one of these four types. A web
  address is `http` or `https` and its host is public. lionagi does not fetch it. Who does may stand in a network where a private address leads somewhere, so such an address is
  refused, in any spelling. A name is not looked up, so one that leads to a private address is sent.

In the request of a Branch the system message is the head. After it each message is a turn: an instruction, an answer, a result under its call, and a message of the program's own
class when its role is `user` or `assistant`. An `ActionRequest` is no turn, since its result shows the call. **Any other message is kept and shown to no model**, as a `Message`
without a role.

- **Violated when**: a value the program gave is missing from what is shown, without a word, a content has a second way to be shown, a message that cannot be rendered is left out without an error, or a message of the user or the assistant is in the
  Branch's view and not in the request.
- **Tests**: `tests/protocols/messages/test_instruction.py`, `tests/protocols/messages/test_action_messages.py`, `tests/protocols/messages/test_image_urls.py`,
  `tests/protocols/messages/test_response_format_fence.py`, `tests/conversation/test_compile.py`.

## Alternatives considered

- **One class with a role, a text and optional fields.** It is nearest to what providers take. A role, the fields and the way a message is shown could then disagree.
- **Read a provider's `{"role": ..., "content": ...}` as the class of that role.** It is a convenience for programs that have such a list. What such a dict means differs between
  providers: a result is under `tool` with one and in a message of the user with another. A program that has the list knows which it is.
- **Find the call of a result by its place.** It saves two ids, and fails where calls run at once or a part of the conversation is shown.
- **Drop a name that the content does not have, as before.** Programs that give more than a message takes would run. Nobody would see that a part of a request was lost.
- **Leave out what is empty at every depth, as before.** It saves a few words of a request: 24 of 442 tokens for a class with five optional fields. A model that is asked whether
  there are errors and is shown none of the list cannot tell "none" from "not looked".
- **Show a message without a role as the user's.** A program may keep notes in a Branch, and the model would be sent them.

## Amendment 2 (2027-01-01): what holds for 2.0

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice. This text
replaces the record of 2026-07-09 and its first amendment.

- **What is an error now and was dropped before**: a name the content does not have, a `response_format` that is none, another role than the class has, a list of several
  arguments, and a message that cannot be rendered, whose `chat_msg` was `None`.
- **`update` and `clone` lost the class an instruction asks its answer in**, since they went by the saved form. They keep it.
- **`AssistantResponse.from_response` has left.** It found the text in the replies of the providers of 1.x. The backends do that now, and nothing called it.
- **`handle_context` has left.** It said whether a context adds to an empty one or replaces it.
- **A message of a program's own class is shown** when its role is the user's or the assistant's. None was.
- **Base64 text of a PNG, a GIF or a WebP** was sent as JPEG.
- **Has another place**: the order of the messages, the one system message, adding and removing (D3), in ADR-0162 D2 and D3; what a request is made of, in ADR-0158 D2; the
  mailboxes (D5), which 2.0 does not have, in ADR-0162 D5; Amendment 1 is D4.
- **Left with what they were about**: the callbacks on an added message (D4), which were for the observers of 1.x, and `Sendable` (D6). What a Session tells of a run is in
  [ADR-0161](ADR-0161-hooks-and-events-of-a-session.md).
- **Left without another place**: the consequences, the table of deltas, and the diagram.

## Amendment 3 (2027-01-02): what is empty is shown

D4 changes: an instruction left out each `None`, blank text and empty list or mapping it held, at every depth and without a word, and so did the text of a call and of a result.
1.x did the same, and no record gave a reason.

- **Origin**: a failure that was measured. `context={"errors": [], "owner": None, "checked": 120}` reached the model as `checked: 120`, a list of rows lost the empty ones and
  with them its count, and a `Literal["a", "", None]` was shown with the one choice `a`.
- **What it costs**: the schema of a class says its defaults of `None` too, where an instruction shows one, which is without the runtime's own check of the answer.
- **`drop_empties` of `minimal_yaml` has left**, since nothing asks for it.
