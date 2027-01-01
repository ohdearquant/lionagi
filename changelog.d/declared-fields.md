### Changed

- The fields of a `Params` or `DataClass` class are looked up by the class as Python compares it. Two such classes whose metaclass calls them equal
  share one list of fields, where each had its own. A class that cannot be hashed, because its metaclass defines `__eq__` without `__hash__`, is refused
  with a `TypeError` when an object of it is made.
