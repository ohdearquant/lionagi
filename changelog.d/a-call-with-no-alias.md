### Fixed

- A tool call the model wrote as `<lact>name(...)</lact>`, without an alias, is told to the model, which writes it again.
  It was read as prose, so a run ended with the call as its answer.
- A call that gives one argument twice is refused, and the model is told the name. The last value was taken without a word.
