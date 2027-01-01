### Added

- `iModel(native_tools=True)` works for every provider of the catalog. Anthropic, Gemini and OpenAI's Responses
  endpoint are now offered the tools of a request as their own as well. Calls asked for as text stay the default.
- A model of `openai`, `deepseek`, `groq`, `nvidia_nim` or `perplexity` resolved through `CATALOG` directly has its
  context window where lionagi knows it, and a request over it is refused before it is sent. `max_input_tokens=None`
  checks nothing.
- The catalog knows the context window of every Claude model Anthropic lists, in Anthropic's spelling and in
  OpenRouter's. The older 200,000-token models are no longer counted as having 1,000,000.
- A `tools` field in the `extra` of a chat-completions backend is sent as written, as on the other HTTP backends. It is
  refused where the backend is also given `tools` of its own.

### Changed

- The Anthropic backend makes its calls with the code of the other HTTP backends. In an envelope of its `calls`,
  `tool_calls` has the shape of the others: an `id` and a `function` with its `name` and `arguments`.
- The settings of an HTTP backend are given by name. Only `model` can be given by its place.
