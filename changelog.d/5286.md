### Added

- `li stats accounts` and the MCP read verb `stats.accounts` show each declared subscription
  account's usage windows as its provider last reported them. For Codex this is the newest
  `token_count` record in the account's rollouts, with each window named by its length in
  minutes; for Claude Code it is the stream's `rate_limit_event`, which an agent run now records
  in its `run.json` as `rate_limit`. No provider is asked and no other process is started. An
  account with no report, an unreadable one or one in an unknown shape says which instead of
  reporting a value.
