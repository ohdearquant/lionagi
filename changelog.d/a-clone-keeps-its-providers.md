### Fixed

- A clone of a Branch has its context providers. In a flow, operations that may run beside each other run on clones, so none of them was shown what the providers of the flow's Branch say, and with `max_concurrent=1` all of them were. What is registered on the clone or the Branch afterwards is its own.
- An operation that a flow runs on a clone has the memory of the Branch it was cloned from. It had the Session's, so a context provider that reads `branch.memory` found nothing when that Branch came with a memory of its own.
