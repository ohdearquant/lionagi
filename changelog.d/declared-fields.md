### Changed

- The fields of a `Params` or `DataClass` class are looked up by the class as Python compares it. Two such classes whose metaclass calls them equal
  share one list of fields, where each had its own.
