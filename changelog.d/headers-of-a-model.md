### Added

- **A model takes headers that go with every request.** `iModel(headers={...})` sends them, as a gateway that signs callers in by a header needs, and `branch.chat(..., headers={...})` adds some for one call. `extra_headers=` and `default_headers=` are taken too, where 1.x took all three and sent the last alone. A header the request has already, such as the one the key goes in, is refused. No error shows a value of eight characters or more, and a saved model holds the names alone: `iModel.from_dict(..., headers={...})` gives the values again.
