### Changed

- A model is shown the empty values of what it is given. `context={"errors": [], "owner": None, "checked": 120}` was shown as `checked: 120` alone, and a list lost its empty entries. The same holds for a guidance or an instruction that is a dict, and for the schema of a `response_format` and of the tools where the instruction shows them, as with `skip_validation=True`: a default of `None` and the choices `""` and `None` of a `Literal` were missing there. A `context`, a `guidance` or a list of tools with nothing in it is still left out.
- `rendered` of an `ActionResponse` says the output when it is empty, and the error of a call that failed.

### Removed

- `drop_empties` of `minimal_yaml` in `lionagi.libs.schema.minimal_yaml`. It writes what it is given.
