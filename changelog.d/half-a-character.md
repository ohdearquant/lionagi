### Fixed

- A text that holds half a character, as one does that was cut in the middle of an emoji, ends no run. In an instruction, a tool's result or a model's answer it raised `UnicodeEncodeError` as soon as `SqliteStore` kept it, and an answer already paid for was lost; an error text that held one left its run open in the store; and a provider refuses a request with one. Two halves that stand together are now joined, and a half alone is `U+FFFD`.
- An emoji that a provider sends in two pieces is given whole by `Branch.run(parts=True)`.
- `Branch.run(parts=True)` gives no piece of `<lact>`, or of `<lact` with another tag right behind it, before the whole answer shows whether it is a command.
- A tool that returns a pydantic model with a field JSON cannot hold no longer ends the conversation with the serializer's error: the model reads the value's text.
- What a tool returns is shown to the model as JSON also where it holds pydantic models in a list or a dict, or keys that are no text. It was shown as Python text, such as `"a=1 when=datetime.date(2027, 1, 2)"` or `{(1, 2): 'x'}`.
