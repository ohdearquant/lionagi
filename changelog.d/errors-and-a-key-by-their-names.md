### Added

- The errors of lionagi are imported from `lionagi`, as `from lionagi import ExecutionError`. They were in `lionagi._errors` alone,
  whose name says that it is not for a program to use. That import goes on to work, and the classes are the same.

### Fixed

- `iModel(provider="ollama", base_url="https://ollama.com/v1")` sends the key in `OLLAMA_API_KEY`. lionagi had a
  setting of that name and sent its value nowhere. Any other Ollama server is sent no key unless `api_key=` gives one, as before.
