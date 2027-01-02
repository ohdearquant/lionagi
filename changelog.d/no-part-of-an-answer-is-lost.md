### Fixed

- A part of an answer that a model wrote under an alias is not lost without a word. A field the turn gave a value for and `OUT{}` left out, a second value
  for the same field, and a plain value beside fields were dropped, and the answer was taken without them. The model is told now and writes `OUT{}` again.
- An output that names a command which failed is not taken, and the model is told what went wrong. It was taken where the command stood beside all the fields.
- A run that an error ends after a turn with a call inside an `<lvar>` no longer tries to close a call to the model that is closed.
