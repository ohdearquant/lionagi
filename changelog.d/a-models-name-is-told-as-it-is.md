### Fixed

- **The events `model.asked` and `model.answered` have the model's name as it is.** One with a character such as `@`, as in `@cf/meta/llama-3-8b`, or that began like a key, was `unknown`. A model without a name, such as a function of yours, is now `None` there and no longer `unknown`.
- **The store names a function that is used as a model by the function's name,** and an object by its class. It named both `Watched`.
