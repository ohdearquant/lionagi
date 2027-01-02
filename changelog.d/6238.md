### Fixed

- A `HOME` that is a relative path is refused with `LionagiHomeNotAbsoluteError` when the user's settings file is asked for and `LIONAGI_HOME` is
  not set. The settings file of a project was read as the user's, which holds the hook commands and plugins that are trusted.
