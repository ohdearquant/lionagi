### Changed

- **`base_url` takes plain `http://` to another machine**, such as a model server on your own network or in another container. 2.0 refused it, and 1.x took a private address with `allow_local_network=True`, which 2.0 needs no more. Without `api_key=` the key in the provider's own variable is never sent there: when that variable is set the model is refused, and the error says what to do. What is sent over plain http, a key too, can be read on the way. The `url` of a backend you build yourself takes it as well.
