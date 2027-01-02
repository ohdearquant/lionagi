### Changed

- A flow file of `lionagi.runtime.flow` has no limit on the items of a fanout unless it names one with `items`, which may be any whole number from 1. The limit was 64, and a file could only lower it.
- `lionagi.runtime.chat.chat` takes the turns of a conversation from its profile when `max_turns` is left out, and has 200 where the profile names none. It had 200 whatever the profile said.

### Fixed

- Conversations that run at once on one actor, or beside another run of it, each hand `say` the entries of their own record. Entries of the other run were handed to it, and its own of the same number were left out. A `notice` could reach the model of the other one.
- The items of a fanout that share an actor are each told to `opened` once, as the run they are. Each was told as several runs.
- A `Flow` made in code is refused for an `output` that names no step and for a `parallel` under 1, as a flow file is. The first failed after all its steps had run, and a fanout of the second never ended.
- `lionagi.runtime.chat.line` says how much of a notice it leaves out.
