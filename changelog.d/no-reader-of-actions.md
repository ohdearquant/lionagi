### Removed

- `ActionRequestModel.create`, which read action requests from a text. No operation calls it. It gave an empty list for a text it could not
  read, and left out a call without arguments. `lionagi.ln.extract_json` gives the JSON of a text or of its code blocks, and
  `ActionRequestModel.model_validate` reads it under the keys `function` and `arguments`.
