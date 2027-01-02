### Changed

- `AppSettings` given a name that is no setting raises a `ValidationError`. The name was ignored.

### Removed

- `AppSettings.get_secret` and `clear_calls` of a scripted model's player. Nothing in lionagi used them. `settings.OPENAI_API_KEY.get_secret_value()`
  gives a key of the settings, and `player.calls.clear()` forgets the calls.
