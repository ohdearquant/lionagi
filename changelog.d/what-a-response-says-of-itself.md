### Fixed

- A request is not repeated where the provider's refusal has `X-Should-Retry: false`, as for one that is larger than a
  limit. It was sent five times, with the waits between. `X-Should-Retry: true`, a 408, a 409 and a 402 with a `Retry-After`
  are tried again.
- A `Retry-After` is waited for where the error is in the body of a 200 too, and where an answer was broken off. The wait
  there was the usual backoff, whatever the provider asked for.
- The id of the request and the rate limits that the provider sent are in `metadata["model_response"]["limits"]` of an answer
  from every provider, and the headers of a refusal in `error.__cause__.headers`. Only Anthropic's had them.
