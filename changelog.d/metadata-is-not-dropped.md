### Changed

- `Element(metadata=value)`, and so every message, Branch and Session, refuses a value that is no mapping and has not
  the form of one. A number or a text was dropped without a word, and a list became a `dict` with its places as keys.
  An object with fields and the JSON text of an object are taken as before.

### Removed

- `to_uuid` of `lionagi.ln`, for which 1.x warned. `lionagi.protocols.ids` has `to_uuid` and `canonical_id`.
- The argument `use_model_dump` of `lionagi.ln.to_dict`, another name of `prioritize_model_dump`.

### Fixed

- `Element.from_dict` of data that has `node_metadata` as `None` beside a filled `metadata` keeps the metadata.
