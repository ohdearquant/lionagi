### Changed

- A run names the run it goes on from in one way. `RunRequest` has `replays`, the id of that run, and `replayed`, how
  many of the entries of `history` are its own, all of them when left out. They replace `continues`, which is gone from
  `RunRequest`, from `RunStore.open` and from a run's row. A store now checks the reference: a run it does not hold, or
  a history that is not that run's, is refused.
