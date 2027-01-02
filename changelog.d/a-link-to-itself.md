### Fixed

- A plugin whose tool is in a file that is a link to itself cannot be trusted, and the other plugins are read. On Python 3.11 and 3.12 it ended
  the search, and with it each call of a plugin's tool, with a `RuntimeError`.
- A plugin that is reached by two names, as through a link, is one plugin. Its tools were an error, as those of two plugins.
- A file of a plugin that was trusted, changed, and then changed back gives its classes the module they are found in again.
- A plugin's file that ran and did not have the function of the tool is run again at the next call, as one that failed.
- A key that is not lionagi's in a `[trusted_plugins."<name>"]` table, such as an `enabled = false` that belongs under `[plugins]`, makes the
  plugin one to be trusted again. It was ignored.
