### Fixed

- A `.lionagi/plugins` directory, or a plugin in one, that the process may not read no longer ends the search for all
  plugins with a `PermissionError`. `.lionagi/plugins` is looked for in each directory above the working directory, so
  one of another user stopped every tool of a plugin. It is listed as invalid, with the reason, and the others are read.
  So is one that cannot be read for another reason, such as a link to itself, which was passed over. Where the listing of
  a directory breaks part way, the plugins it had told of by then are read too.
