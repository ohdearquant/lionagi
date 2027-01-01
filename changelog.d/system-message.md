### Changed

- **The system text goes to the model as the system message.** It was written as `Guidance:` into the first instruction. A run with tools has it in the same message, in front of what lionagi says of the tools.
- **Each message of a Branch is a message of the request.** The result of a tool is one of its own, under the call it is of, as in `[add(a=1, b=2)] 3`. It was written into the context of the next instruction, and answers that follow each other were joined into one.
- **What a context provider says stands right before the instruction**, as a message of its own. It stood with the system text, so a provider whose text changed made the model read the whole conversation anew. Providers are asked for a Branch without a system message too.

### Fixed

- An instruction with `plain_content` no longer leaves the system text out of the request.
