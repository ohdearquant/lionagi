### Fixed

- **The events `model.asked` and `model.answered` have the names of the model and its provider as they are.** One with a character such as `@`, as in `@cf/meta/llama-3-8b`, or that began like a key, was `unknown`. A model without a name, such as a function of yours, is now `None` there and no longer `unknown`.
- **What `on_turn` raises is raised by `ReAct` at every turn.** At the last one it was caught, and `ReAct` returned an earlier round's text. So was an error in your own `response_format`, and the one that `response_kwargs={"handle_validation": "raise"}` asks for. These are raised now, as `operate` raises them.
- **A function that hears `command.requested` gets a copy of the arguments.** Changing them there changed what the tool was called with.
- **The store names a function that is used as a model by the function's name,** and an object by its class. It named both `Watched`.
