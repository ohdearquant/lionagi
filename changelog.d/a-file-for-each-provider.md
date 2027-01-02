### Changed

- What lionagi knows of each provider is in a file of its own, `lionagi/backends/configs/<provider>.toml`, which is
  installed with the package: the address, the variable of the key, the models and the input tokens they take, the
  prices and the words its answers use. The values are those the code had. A server that speaks the OpenAI chat
  protocol is in the catalog once it has such a file.
- `CATALOG.providers` is in the order of the names.
