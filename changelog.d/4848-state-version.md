### Changed

- `li state migrate` reports when it creates a store, upgrades the schema version,
  repairs a current-version store, or finds nothing to migrate. A completed
  LionAGI 0.38.0 store already uses the schema version required by 1.0.0.
- `li state version` shows the recorded and target schema versions while writers
  continue running. Use `--machine` to read the result as JSON.
