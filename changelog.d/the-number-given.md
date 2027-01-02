### Changed

- `num_parse_retries` of `communicate` and `max_extensions` of `ReAct` are used as given. 1.x lowered them to 5 and to 100, with a warning.

### Removed

- `Meta` of `lionagi.ln` and `lionagi.ln.types`, which only the fields of the `Spec` that left had used. A tuple or a `NamedTuple` does the same.
