# ADR-0119: Deterministic declaration and configuration substrate

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: architecture
- **Date**: 2026-08-16
- **Relations**: [ADR-0050](ADR-0050-foundational-utility-and-typed-adaptation-strata.md) says where `lionagi.ln` stands;
  [ADR-0163](../011-operations/ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md) says how a form is declared;
  [ADR-0165](ADR-0165-what-three-earlier-records-mean-for-2-0.md) D1 and D2 say what became of registries and digests

## Context

This record was written in August 2026 to give a package with its own schema layer, a state database and permission policies one way to declare a
value, compare it and hash it. That is on `release/1.x`, and so is
[the record as it was](https://github.com/ohdearquant/lionagi/blob/release/1.x/docs/adr/ADR-0119-deterministic-declaration-and-configuration-substrate.md),
with D1 to D8. `main` kept two base classes, `Params` and `DataClass`, and the two values `Undefined` and `Unset`. The options of `alcall` are a
`Params`, and the content of a message is a `DataClass`. This is what holds for them.

## Decision

### D1: three ways to have no value

| Value | It says |
| --- | --- |
| `Undefined` | the field is not there |
| `Unset` | the field is there, and nobody gave it a value |
| `None` | somebody gave it, and it is `None` |

`is_sentinel(value)` is true for the first two and for nothing else. `False`, `0`, an empty text and an empty list are values like any other.

`to_dict()` leaves out the first two and writes `None`. A class that means nothing by `None`, or by an empty text or container, says so with
`none_as_sentinel` or `empty_as_sentinel` of its `ModelConfig`, and its `to_dict()` leaves those out too. Any class may, and a subclass inherits it.

With `mode="json"` every value inside is written as JSON has it. What JSON can not say is refused and not guessed: a number that is not finite, bytes,
and an `Undefined` or `Unset` inside a list or a dict.

- **Violated when**: `to_dict()` gives a field that is `Undefined` or `Unset`, or leaves out one that is `None` and the class did not ask for that.
- **Tests**: `tests/libs/utils/test_sentinel_types.py`, `tests/libs/test_types_json_projection.py`, `tests/ln/test_equality.py`.

### D2: `Params` does not change, `DataClass` does

`Params` is for options, `DataClass` for what is filled in as the work goes on. Both take their fields from `@dataclass`. A field whose name begins with
`_` is the class's own and is in none of what follows.

A field that is not given has its default, or what its `default_factory` makes. One that has neither is `Unset`, or stays `Undefined` with
`prefill_unset=False`. With `strict=True` a field without a value is refused. A name that is no field is refused before any factory is called.

`with_updates()` gives another instance with some fields changed. The first stays as it was.

- **Violated when**: a declared default is not used, or `with_updates()` loses what a field held.
- **Tests**: `tests/libs/test_types.py`, `tests/ln/test_mutable_model_contract.py`.

### D3: fields keep the order in which they are declared

`field_names()` and `to_dict()` give the fields in that order, those of the base class first. What a model is shown is written from them, so the order
must not depend on a set.

- **Violated when**: the same class gives its fields in two orders.
- **Tests**: `tests/libs/test_types.py`, `tests/libs/test_types_json_projection.py`.

### D9: two values are equal when they are of one class and their fields are equal

Equal is what Python says of the fields, so `1` and `1.0` are equal. The hash of a `Params` is that of its class and its fields, and a field without a
hash gives Python's own `TypeError`. A `DataClass` has no hash, because it changes.

`to_list(unique=True)` keeps the first of each group of equal values, in order. It looks up a value that has a hash. One without is compared with the
others that have none, which for some thousands of them takes the better part of a second. Two values that can not be compared are both kept.

- **Violated when**: two values of one class with equal fields are unequal, or `to_list(unique=True)` drops a value that is equal to none it kept.
- **Tests**: `tests/ln/test_equality.py`, `tests/libs/hash/test_hash_obj.py`.

## Consequences

- A field that was not given and one that was given as `None` can be told apart, by a program and in what is written.
- Who wants a value to be a key gives it a `Params` whose fields have a hash.

## Alternatives considered

- **pydantic for these too.** It checks and converts what it is given. An option and a part of a message are made by code that already has the value, and
  pydantic has no name for a field that nobody gave.
- **`dataclasses.asdict`.** It copies every value and writes the two that mean nothing.
- **A key made from the contents**, which told `1` from `1.0` and needed 900 lines and a cache.

## Amendment 1 (2026-12-31): equality is Python's

D9 took the place of D4. Comparing two `Params` takes 0.2 microseconds where it took 21. Any class may set the two flags of D1, which only classes on a
list inside lionagi could.

## Amendment 2 (2027-01-01): the record holds what is true of 2.0 and no more

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the
project's own choice.

- **D4 has left.** D9 has its place since Amendment 1.
- **D5 has left.** It was about the `Spec` and `Operable` of `lionagi.ln.types`, which are not in 2.0. The runtime has a pair of its own, and ADR-0163 D1
  and D2 say what a form is declared with.
- **D6 and D7 have left.** They were not built, and ADR-0165 D1 and D2 say why 2.0 does without.
- **D8 has left.** It listed tests for all of the above. Each decision names its own.
- **The fields of a class are looked up by the class.** They were kept by its `id()`, with a finalizer, so that two classes whose metaclass calls them
  equal were told apart. Such classes now share their fields, and a class that cannot be hashed is refused. No class of either kind is known.
