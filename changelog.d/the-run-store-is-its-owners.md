### Security

- A file that `SqliteStore` makes can be read and written by its owner alone. It took the process's default before,
  which on most systems lets every user of the machine read the conversations in it. A file that is already there keeps
  its permissions: `chmod 600 runs.db` changes one that was made before.
- `Project` makes the folder in your home, when there is none, for its owner alone.
