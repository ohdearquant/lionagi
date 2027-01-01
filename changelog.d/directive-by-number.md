### Changed

- A `Directive` of `lionagi.runtime.record` names its entries by number in `seqs`, which is empty when none are given. One made with names alone was
  looked up by name each time the view was built, and now hides or shows nothing. The context commands have always given the numbers.
