### Fixed

- An entry of a test script whose `when` has several conditions is given only when all of them hold. Of `prompt_contains`, `prompt_regex` and
  `has_tool` only the first one set was read, and the others were ignored.

### Changed

- A condition on the prompt reads the last user message of `messages`. `ScriptModel.next` no longer reads a top-level `input` of the request it is
  given.
- A script with an entry of an unknown `type` is refused with pydantic's own message, which names the types there are.
