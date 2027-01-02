### Fixed

- When an error ends a run or a flow and the store then does not take how it ended, a warning is logged with the store's error. It was dropped, and
  the run stayed open in the store with nothing to say why. What the caller gets is the error that ended the run, as before.
