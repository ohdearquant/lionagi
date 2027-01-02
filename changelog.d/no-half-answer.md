### Fixed

- An answer the model declined is an error that says why, and is asked for once. `error.details["declined"]` is `True` for it, so a program can
  ask another model. Over HTTP it was an empty answer after five billed requests, or the part that was written before. A
  Claude Code answer that was declined has the same detail.
- An answer a provider broke off, by a filter or for a fault of its own, is asked for again and then an error. The part that had come was taken
  for the whole answer.
- An answer of a Claude model that ends at the context window counts as cut at a limit.
- Texts of an Anthropic answer that stand side by side, as those with citations do, are one text. Each was put on a line of its own, which broke
  sentences and JSON.
