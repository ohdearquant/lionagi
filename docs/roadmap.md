# Roadmap

## Two lines

| | 1.x | 2.x |
|--|--|--|
| Install | `pip install lionagi` | `pip install "lionagi @ git+https://github.com/ohdearquant/lionagi@main"` |
| Now | the default | in development, no release yet |
| From 2.0.0, planned for March 2027 | `pip install "lionagi<2"` | the default, `pip install lionagi` |

**2.x** is the core library on the `lionagi.runtime` package, developed on `main`. New features go here. A name
or an argument may still change before 2.0.0.
[ADR-0147](adr/ADR-0147-lionagi-2-on-the-lion1-kernel.md) records why.

**1.x** carries `lionhub`, Lion Studio and the `li` command beside the 1.x core. It is kept with fixes on the
`release/1.x` branch for at least six months after 2.0.0 is final, and until at least 2027-09-30. 1.6.2
warns of the uses that 2.0.0 does not have, except those the [notes on 2.0.0](releases/v2.0.0.md) name. A program
that is to stay on 1.x should require `lionagi<2`.

## After 2.0.0

- `base_url` for Anthropic, Gemini and OpenAI's Responses endpoint, so that a gateway speaking their own protocols
  can be used ([#5934](https://github.com/ohdearquant/lionagi/issues/5934)).
- `lionhub` moves to the 2.x core, as a distribution of its own.

## Compatibility

A public name can be removed or renamed in any 2.x release, and the changelog lists it. See the
[policy](governance/standards/deprecation-policy.md).
