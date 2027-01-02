### Removed

- `Actor.gate` of `lionagi.runtime`. The loop checks the privileges and asks the before hooks by itself; use `Actor.before` to refuse a command.
