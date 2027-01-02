### Fixed

- The file tools of `lionagi.handlers` open a file from their root down and follow no link on the way. A directory that another process replaced by a link
  between the check of a path and its opening was followed, and a file outside the root was read or written. `search`, which hands its path to another
  program, still trusts the directory not to be changed under it, and so does every tool on Windows.
- `write` refuses a path that ends in `/`. It made a file of that name.
