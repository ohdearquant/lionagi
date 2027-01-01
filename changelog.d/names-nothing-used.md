### Removed

- `synchronized` of `lionagi.ln`, which nothing in lionagi used, and the second name `ItemNotFoundError` of `NotFoundError` in `lionagi._errors`.
- The settings `EXA_API_KEY`, `TAVILY_API_KEY` and `FIRECRAWL_API_KEY`, which nothing read: a web search tool takes its key from the program.
- `from_yaml` of `ScriptModel` and `TestBranch` in `lionagi.testing`. A script file is JSON; load a YAML one yourself and pass the dictionary.
