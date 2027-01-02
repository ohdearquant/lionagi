### Changed

- `Element(metadata=value)`, and so every message, Branch and Session, refuses a value that is no mapping and has not
  the form of one. A number or a text was dropped without a word, and a list became a `dict` with its places as keys.
  An object with fields and the JSON text of an object are taken as before.

### Removed

- `to_uuid` of `lionagi.ln`, for which 1.x warned. `ID.get_id` of `lionagi.conversation.element` takes an id or its text.
- The argument `use_model_dump` of `lionagi.ln.to_dict`, another name of `prioritize_model_dump`.
  Given, it is a `TypeError` that names the other.

### Fixed

- `Element.from_dict` of data that has `node_metadata` as `None` beside a filled `metadata` keeps the metadata.
- `lionagi.ln.to_dict(model, name=value)` with an argument that the method of the object does not take is an error. It
  gave the fields as numbered pairs, `{0: ("name", "value")}`. A `dict` that is given still has no use for such arguments.
