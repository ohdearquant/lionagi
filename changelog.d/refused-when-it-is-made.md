### Fixed

- **A `Tool` whose `tool_schema` names no function, and a system message that is no text, are refused when they are made.** They failed later with a bare `KeyError` or `TypeError` that named neither.
- **The snippet of a web search result that is cut at 1,000 characters says so**, with ` [cut]` at its end.
