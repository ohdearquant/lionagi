### Added

- **The model backends keep their connections.** Calls in one event loop share them, so a turn of a conversation that follows within a minute of the last one opens none. Before, each call of a model opened its own, which costs about 30 to 45 ms to a provider nearby.

### Changed

- **lionagi requires `httpx` again.** The model backends send with it. A server of MCP at an address needs no extra.
- **A cancelled call of a model closes its connection at once.** Before, its request went on in a thread until the provider answered or the time was up.

### Removed

- **The extra `mcp-http`.** `httpx` comes with lionagi.
