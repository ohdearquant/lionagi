### Fixed

- A correlation id that holds a lone surrogate, which is what a byte that is not UTF-8
  becomes in a command-line argument, is now refused before the run starts, from
  `--correlation-id`, from an MCP submit's `correlation_id` and by `check_correlation_id`.
  It used to pass that check, and the run could then fail when its arguments, environment
  or notice were written.
