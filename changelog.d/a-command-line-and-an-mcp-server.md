### Added

- **A command line, `lion`, in the package `lionagi-cli`.** `lion run`, `lion chat` and `lion flow` run the profiles and flows of a directory,
  and `lion runs` and `lion show` read what they did. It is installed with `lionagi[cli]`. It is not the `li` of 1.x and does not read its files.
- **An MCP server, `lionagi-mcp`.** Another agent lists the profiles and flows of a directory and runs them. It is installed with `lionagi[mcp]`.
- **`lionagi.project`,** which both are built on: a directory with profiles, flows and the store of what ran.
- **`lionagi.runtime.chat.chat` takes `replays=`,** the run its `history` is from, and then does not write that history a second time.
