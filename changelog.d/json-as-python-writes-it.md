### Changed

- **JSON is written and read as Python's own `json` does it, without the limits `orjson` had.** `json_dumps` and a saved
  Branch take an integer of up to 4,300 digits, a dict key that is a number, `None`, a date, a UUID or an `Enum` member, a named
  tuple, any `Mapping`, a `time` with a time zone and a subclass of `float` or `datetime`, each of which was a `TypeError`.
  `json_loads` reads an integer past 64 bits exactly, where it gave a float. A small float is written as Python writes it,
  `1e-07` and not `1e-7`, so a hash of a text with one differs from 1.x. How deep a value may be nested is what Python can
  follow, in place of 254 levels written and 512 read.

### Removed

- `allow_non_str_keys` of `json_dumps` and `json_dumpb`: a key is always written as its text.
