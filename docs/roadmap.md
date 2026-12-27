# Roadmap

## Two lines

**2.x** is the core library on the `lionagi.runtime` package, developed on `main`.
[ADR-0147](adr/ADR-0147-lionagi-2-on-the-lion1-kernel.md) records why.

**1.x** carries `lionhub`, Lion Studio and the `li` command beside the 1.x core. It is kept with fixes on the
`release/1.x` branch until at least 2027-07-01.

## After 2.0.0

- `base_url` for Anthropic, Gemini and OpenAI's Responses endpoint, so that a gateway speaking their own protocols
  can be used ([#5934](https://github.com/ohdearquant/lionagi/issues/5934)).
- `lionhub` moves to the 2.x core, as a distribution of its own.

## Compatibility

Within 2.x a public name is removed only after a release that warns of it. See the
[deprecation policy](governance/standards/deprecation-policy.md).
