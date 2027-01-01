### Fixed

- An entry of a test script whose `when` has several conditions is given only when all of them hold. Of `prompt_contains`, `prompt_regex` and
  `has_tool` only the first one set was read, and the others were ignored.

### Changed

- A script with an entry of an unknown `type` is refused with pydantic's own message, which names the types there are.
