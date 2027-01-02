### Fixed

- `operate(response_format={"verdict": "..."})` keeps the keys of the dict when `reason=True`, `actions=True` or `field_models=`
  ask for more beside them, and gives one dict with all of it. The keys were dropped without a word.
- A key inside `OUT{...}` is a field's when the two differ in case and separators only, as in an answer in JSON. A key that is
  like a field the answer leaves out is told to the model, which is asked again. Until now the value was lost where the
  field has a default. Two keys that both mean one field, neither of them its name, are told as well. One of the two values
  was dropped. A key that may be either of two fields', such as `UserId` for `user_id` and `userid`, is told too.
- A field that is read from inside a key, by an `AliasPath`, is found under another writing of that key, and when the key is
  given as `<lvar name.key>`. Its value was lost.
- A class whose fields have an `alias` goes by the same rule, under its aliases, and `Branch.parse` reads such a class. It asked
  the model for a text that was right as it was.
- `operate(response_format=RootModel[dict[str, int]])` gives the answer. It raised a `TypeError` once the model had
  answered.
- `extra={"stream": False}` of an HTTP backend no longer breaks a call whose answer is given in parts.
