### Fixed

- An answer whose keys are all no field's is told to the model, which is asked again. For a class whose fields all have a
  default, `operate` and `communicate` returned an object of defaults, as if the model had said so. An answer under the
  name of its class, such as `{"Settings": {...}}`, is read.
- Of two answers in one text that differ, the first was taken, which could be the draft. The model is told that one is
  wanted. One that does not fit the class may still stand beside the answer.
- An answer in a `RootModel` of a list or of a plain value is read, as JSON and in the command language. Each was refused.
- `Branch.parse` leaves keys that are no field to the class: `extra="allow"` keeps them and `extra="forbid"` refuses them,
  as with `operate`. They were dropped.
- A `response_format` that is no pydantic class and names no keys, such as `int`, `list[str]` or an `Enum`, is a `TypeError`
  before the model is asked. Most were asked about five times in vain.
