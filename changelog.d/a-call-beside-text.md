### Changed

- When a provider hands back a tool call beside text although no tools were offered, both are read as the model's turn: the text, then
  the call. The turn was refused whole before, and a `Branch.chat` that met one failed.

### Removed

- `lionagi.runtime.actor.ReplyError`, the `refused` argument of `Reply` and the `refused` status of a model call. Nothing sets them any more.
  A backend that cannot answer raises.
