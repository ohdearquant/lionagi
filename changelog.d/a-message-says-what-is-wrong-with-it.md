### Changed

- The content of a message, given as a dict, refuses a name it does not have. `Instruction(content={"instrucion": "..."})`
  was an empty instruction, and the model was sent nothing of it. Names that an early 1.x saved are read into the
  metadata, under `content_1x`.
- `response_format` of an `Instruction` refuses what is no Pydantic model and no dict. It was left out.
- A message refuses a `role` that is not the one of its class. `Branch(messages=[{"role": "user", "content": "..."}])` made
  a message without a role, which no model is shown.
- The arguments of an `ActionRequest` and of an `ActionResponse` are a dict, an object with fields or the JSON text of an
  object. A list of two or more is refused: a list became a dict with its places as keys, and of a list in JSON the
  first was taken and the others dropped. A list of one is that one.
- `chat_msg` of a message that cannot be rendered raises the error, where it was `None`.
- A message of a class of your own with the role `user` or `assistant` is shown to the model.

### Removed

- `AssistantResponse.from_response`, which read the replies of providers as 1.x had them. Write
  `AssistantResponse(content={"assistant_response": text})`.
- `handle_context` in the content of an `Instruction`. It had no effect.

### Fixed

- `message.update` keeps the class an instruction asks its answer in, which it dropped, also when `context=` or
  `guidance=` was given to `branch.chat` beside an `Instruction`. It refuses a name that the content does not have, and a
  content without fields. Both were left out without a word.
- `message.clone` keeps that class too.
- An image given as base64 text is sent as the type it is. A PNG, a GIF and a WebP were sent as JPEG.
- An instruction of `0` or `False` is sent.
