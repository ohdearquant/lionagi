### Fixed

- A command refuses an argument that its Spec has no field for, and the model is told which there are, as it is for a
  function. `look(path="x", limt=3)` ran with the default `limit`, and nobody was told. The dict that a before hook gives
  in place of the arguments is held to the same. A Spec that sets `extra`, or has a model validator that is given the
  arguments first, decides for itself, as before.
