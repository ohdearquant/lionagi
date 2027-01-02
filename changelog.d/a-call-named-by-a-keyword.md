### Fixed

- **A model's own tool call to a name that is no name in LNDL does not cost the turn.** When no tools were offered, a call to `from` or `None` made the whole turn unreadable, and one to `web-search` was kept as a text. Such a call is now told as an unknown command, with the name and the arguments the model gave, as it is when tools are offered.
