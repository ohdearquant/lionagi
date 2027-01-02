### Fixed

- **Runtime**: a model that keeps writing nothing to run is shown a call of one of its own commands, in the
  language of its profile. It was shown `<lact a1>list_dir(path=".")</lact>` whatever it had, also under
  `program`, which has no such tag. A model without commands is shown none. Under `program` the notice says
  "your last turn held no program" and no longer "contained no LNDL".
- **Runtime**: what is said of entries out of view names `context.show` only to a model that has it.
