### Changed

- `Instruction`, `System`, `AssistantResponse`, `ActionRequest`, `ActionResponse`, `Tool`, `LionTool`, `ActionGovernanceDeniedError`, `SpawnRequest` and `EscalationRequest` are imported
  from `lionagi`, as `Message`, `Element` and the classes of memory and of context providers are.

### Removed

- The package `lionagi.protocols`, with every path under it. Its classes are in `lionagi.conversation`, and the migration guide has a
  row for each name. What was saved under the old paths still loads.
- `to_uuid` and `canonical_id` of `lionagi.protocols.ids`. `ID.get_id` of `lionagi.conversation.element` takes an id, its text or an
  object with an `id`.
