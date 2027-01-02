### Fixed

- A turn that Anthropic paused is carried on, in up to five requests, each of which is in the cost. A model that used a tool Anthropic runs, such as its web
  search, for longer than one request takes came to an error, and before that to the part it had written.
- What a tool that Anthropic runs brought is not taken for the size of the conversation. It raised the estimate of each later request, which
  `max_input_tokens` could then refuse.
