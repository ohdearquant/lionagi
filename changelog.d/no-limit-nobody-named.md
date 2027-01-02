### Changed

- A run has no limit on its context when nothing sets one. It was 200,000 tokens, so `operate` with a form, `parse`, `ReAct` and a `run` with tools
  refused a longer conversation for a model made without `max_input_tokens=`, also where the model takes a million. Set `max_input_tokens=` on the
  `iModel`, or `context_budget=` on a `RunRequest`, to end a run there. Without one the model is told the size of the context and no limit.
