### Added

- **`base_url` takes the address of a gateway for Anthropic, Gemini and OpenAI's Responses endpoint too.** 2.0 refused it, and 1.x took it. The server is sent that provider's own requests, with the `api_key` given, or else with the key in the provider's variable when that is set. What a call cost at another server than Anthropic's is unknown, since the prices lionagi has are Anthropic's own. Perplexity's Agent API, which takes the requests of OpenAI's Responses, is reached the same way. The backends take the address as `url`, with `credentials` for it.

### Fixed

- **`iModel.from_dict(data, api_key="")` sends no key to an address that stands in `data`**, as with no `api_key`. An empty one sent the provider's own.
