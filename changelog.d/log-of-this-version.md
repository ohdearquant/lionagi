### Removed

- `load_log` of `lionagi.runtime.checkpoint` has no `ran` and no `usage`. Rows that are no entries are skipped, and a program that writes its own kinds of rows
  reads them itself.
- A stored run is read as 2.0 writes it. A row with a directive or a reason that 2.0 does not have raises a `ValueError`, one without the numbers of a
  directive's entries a `KeyError`, and a stored turn with two `OUT{}` declares nothing.
