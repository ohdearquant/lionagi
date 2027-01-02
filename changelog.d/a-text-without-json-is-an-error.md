### Fixed

- **`fuzzy_validate_mapping`** raises a `ValueError` for a text without JSON and for an object that gives no
  mapping, as its `suppress_conversion_errors=False` says. It returned `{}`, or the fields to fill, as if the
  input had been read. An empty text still has no keys.
- **`communicate(request_fields=...)`** returns `{}` for every answer that holds none of the fields. An answer that
  was a JSON list was a `ValueError`.
- **An answer that is a JSON list of plain values, `[1]`,** is no answer to a form, and the model is told so. A class
  whose fields all have defaults was returned with those defaults, as if the model had filled it in.
