### Changed

- `Codex` and `CodexSession` start any release of the Codex command line that passes a check on your machine, and no
  longer only the releases lionagi had measured. Before the first prompt on a release the backend starts it with its
  provider's address set to a server of its own, and reads which tools the program offers the model. No model is asked
  and nothing is spent. The result is kept for a day under the lionagi home (`LIONAGI_HOME`, else `~/.lionagi`). A
  release that offers a tool of its own is refused by an error that names the tool.

### Removed

- The `unmeasured` option of `Codex` and `CodexSession`, and the lists `MEASURED` of `lionagi.backends.codex` and
  `lionagi.backends.claude_code`. The check takes their place.
