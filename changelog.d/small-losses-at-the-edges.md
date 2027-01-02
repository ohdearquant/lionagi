### Fixed

- An error of lionagi that is pickled or copied, as one that comes back from a process pool, keeps what it holds. `details` and
  `status_code` of a `LionError` were lost, and with them the `reason` of an `InputTokenCapError`. Of `SettingsLocationError`,
  `ManifestError`, `PluginActivationError`, `PluginToolCollisionError` and `UnknownCommand` nothing could be read back: a `TypeError`
  took their place.
- The first line of a dotenv file that begins with a byte order mark, as some editors on Windows write it, was lost without a word.
  It is read.
- A dotenv file that is not UTF-8 is refused with a `ConfigurationError` that names the file and the line. It was a
  `UnicodeDecodeError` that named neither.
- `import lionagi` no longer sets the level of the logger `lionagi` to `INFO`, which hid all it logs at `DEBUG`: with
  `verbose_action=True` the lines that tell of each tool call were written nowhere, also in a program that had turned its logging to
  `DEBUG`.
