# ADR-0119: Deterministic declaration and configuration substrate

- **Status**: Accepted
- **Kind**: Aspirational
- **Implementation-status**: partial — `Params` honors declared dataclass defaults and
  per-instance `default_factory` values; `Params` and `DataClass` share ordered instance-field
  discovery, exclude `ClassVar` declarations, serialize in declaration order, and preserve full
  declared public-field state across updates; `Operable` selection and legacy `OperableModel`
  materialization retain declaration order, and multiple unnamed specs are accepted; legacy
  sentinel collapse is isolated behind a closed compatibility inventory; lightweight JSON
  projection delegates nested values to LionAGI's internal serializer, and omitted `Spec` base
  types are `Undefined`; `Params`, `Meta`, and `Spec` use one typed structural equality/hash
  projection, production declarations use the explicit `eq=False` authority, and declaration,
  field-layout, sentinel, singleton, annotation, and Pydantic model caches use identity-safe keys;
  mutable `DataClass`/`HashableModel` families are unhashable, and mutable dataclasses and
  operation DTOs key each value they can and compare a keyless value pairwise; what equality
  and the two sentinel flags are in 2.0 says [Amendment 1](#amendment-1-2026-12-31-equality-is-pythons-and-any-class-may-set-the-two-flags); registry
  snapshots (D6) and canonical durable serialization (D7) are not built and not planned for 2.0
  ([ADR-0165](ADR-0165-what-three-earlier-records-mean-for-2-0.md) D1, D2); `lionagi.models` is gone, and what this record says of `HashableModel`,
  `FieldModel` and `OperableModel` holds for 1.x
  ([ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md) Amendment 11)
- **Area**: utilities
- **Date**: 2026-08-16
- **Relations**: extends ADR-0050 (foundational utility and typed adaptation strata); required
  by ADR-0118 (declared entity schema) and the subsequent dispatch, harness, modularity, and Run
  records

## Context

LionAGI already has the right foundational vocabulary. `Undefined` and `Unset` distinguish
absence from a present-but-unresolved parameter. `Params` and `DataClass` distinguish immutable
configuration from mutable runtime state. `Spec` describes a field without committing to a
validation framework, and `Operable` holds an ordered set of those descriptions. ADR-0050
records those intended strata accurately.

The rest of the repository nevertheless authors configuration and wire contracts as unrelated
Pydantic models, plain dataclasses, dictionaries, string enums, and hand-written serializers.
ADR-0118 would make that worse if it introduced a second frozen schema-spec hierarchy without
first making the existing one safe for schema hashes, migrations, policy snapshots, and generated
wire models.

The current foundation also contains defects that are harmless in some dynamic-model uses and
fatal when it becomes an authority.

**P1 — `Params` does not honor declared dataclass defaults.** Its custom constructor sets only
caller-provided keywords and then changes remaining `Undefined` values to `Unset`. A declared
literal default or `default_factory` is therefore bypassed. Existing agent mode parameters can
construct with `behaviors is Unset` even though the dataclass declares an empty-string default.
Configuration cannot be canonical if omitting a field produces a different value from the field
declaration.

**P2 — ordered declarations become unordered at selection boundaries.** `Operable` stores a
tuple, but `get_specs(include=...)` iterates the caller's set. `OperableModel.new_model` converts
an ordered field collection to a set again. The loss reproduces: on a four-field `Operable`
declared `alpha, beta, gamma, delta`, `get_specs(include={"delta", "alpha", "gamma"})` returns
`('delta', 'gamma', 'alpha')`, which is not a subsequence of declaration order, and different
`PYTHONHASHSEED` values reorder it again.

Today that reaches generated field order, and it does not yet reach the hash. `Params.__hash__`
routes through `hash_dict`, whose `_generate_hashable_representation` sorts mapping items, so a
set-ordered `to_dict()` produces the same digest as a declaration-ordered one. The masking is
accidental: it depends on one helper sorting on the way past, and it disappears the moment any
consumer hashes the emitted order rather than the mapping. That is an argument for D7's separate
canonical-bytes surface, not a reason to leave the loss in place, and it is the reason the defect
is currently invisible to tests. Where the order does escape unmasked, it invalidates a schema
hash, migration plan, signed policy snapshot, or generated API contract.

**P3 — equality and hashing do not share one projection.** `Meta` can compare two dictionaries
as equal while hashing their different string renderings. Equal `Meta` and `Spec` objects can
therefore occupy separate set entries. `Params.__eq__` and `DataClass.__eq__` compare only their
hashes, so a collision can make unequal values equal, and a subclass reaches that behavior only
when it declares `eq=False`; the default `@dataclass(frozen=True)` decoration shadows it with a
generated `__eq__` instead. Which of the two semantics a declaration gets is decided by a
decorator argument rather than by the base class, which D4 closes. `HashableModel` is mutable
while its hash depends on its content; mutation after insertion breaks set and dictionary
membership.

**P4 — the unnamed-field contract is accidental.** `Operable` intends to enforce uniqueness
only among declared names. It filters `None` but not `Undefined`, so two unnamed `Spec` objects
are rejected as duplicate `Undefined` names. A low-level field description should be allowed to
remain unnamed until an adapter that requires a name materializes it.

**P5 — framework and storage concerns leak back into the neutral layer.** The current
`Spec -> FieldModel -> FieldInfo -> model builder` path is duplicated by mutable
`OperableModel`. Production ReAct code still constructs the latter. ADR-0118 needs SQLAlchemy,
codec, foreign-key, index, and migration information, but placing SQLAlchemy objects or a second
storage-only field class in `ln.types` would reverse the dependency direction ADR-0050 protects.

**P6 — registration is often an import side effect.** Self-registering entities and global hook
or provider catalogs make the effective contract depend on which optional modules happened to
import first. That conflicts with deterministic schema generation and with an SDK installation
that does not load StateDB, CLI, Studio, or providers.

**P7 — the Krons reference demonstrates the intended composition but is not a source-port.** Its
field/type metadata and adapter separation are useful. It also retains set-ordered allowed keys,
content-dependent mutable hashes, and at least one validation path where a custom constructor
prevents `__post_init__` from running. Porting the files would copy the exact failure class this
record removes. The rule is the same as ADR-0118: port the pattern, not the file.

**P8 — runtime hashability is not durable identity.** Python `hash()` is process-local, callable
identity has no cross-process meaning, and omission-oriented `to_dict()` cannot both hide unresolved
fields and prove a signed/persisted snapshot is resolved. Dependent ADRs need a named byte and
digest contract rather than assuming `__hash__` or ordinary wire JSON is one.

| Concern | Decision |
|---|---|
| Absence | D1: `Undefined`, `Unset`, and `None` remain three distinct states with one shared serialization rule. |
| State shape | D2: `Params` is immutable configuration; `DataClass` is mutable runtime context; declared defaults are honored. |
| Order | D3: declaration order is canonical and survives selection, composition, serialization, hashing, and adapter emission. |
| Equality and hashing | D4: equality compares structural values, hashing uses the same canonical projection, mutable values are unhashable, and the subclass decoration that decides which implementation is in force is fixed rather than left to each declaration. |
| Field/schema composition | D5: `Spec` describes one field and `Operable` one ordered shape; domain adapters add Pydantic, SQLAlchemy, wire, or policy semantics. |
| Registries | D6: registries are explicitly composed immutable snapshots; imports never mutate the active contract. |
| Durable identity | D7: resolved snapshots have one versioned canonical-byte envelope and digest; runtime `__hash__` is never persisted. |
| Enforcement | D8: cross-process determinism, house-rule imports, compatibility, and mutation tests are merge gates. |

This record deliberately does not decide:

- the persistence entity vocabulary, physical schema, or migration algorithm; ADR-0118 owns it;
- hook phases, action authorization, provider capability policy, or Run fields; their ADRs consume
  this substrate;
- whether Pydantic remains the public SDK modeling library; it remains an adapter/materialization
  target;
- a universal base class for every LionAGI object. In particular, persistence rows do not become
  `Element` merely to reuse serialization;
- a multi-distribution package split. This record makes such a split possible but does not choose
  one.

## Decision

### D1 — Three absence states have one meaning everywhere

The canonical states remain:

```python
Undefined  # the key or field is not part of this input/projection
Unset      # the parameter exists but is unresolved; inherit or resolve later
None       # the caller explicitly supplied null / no value
```

Identity, not truthiness, distinguishes sentinels. `False`, `0`, `""`, and empty containers are
ordinary values unless a domain-specific adapter explicitly declares otherwise. New core
configuration must not enable `none_as_sentinel` or `empty_as_sentinel`.

> **[Amendment 1](#amendment-1-2026-12-31-equality-is-pythons-and-any-class-may-set-the-two-flags) replaces the closed list below for 2.0.**

Those two flags survive for compatibility adapters whose old contracts already collapse those
values, and the set of adapters allowed to set them is a closed enumerated list, not a capability
any adapter may claim. The list lives beside the flags as a module-level constant of call-site
identifiers; a call site absent from it raises rather than collapsing, and the D8 gate fails a
diff that sets either flag from a site the list does not name. Adding a site is an edit to that
constant, reviewed as a contract change. Otherwise the carve-out grows by usage and the
three-state rule becomes advisory in exactly the places that already had the loosest contracts.

The supported public helpers implement identity semantics only and reject either legacy flag.
`Params` and `DataClass` resolve the first class that declares their `ModelConfig` and validate
each enabled axis against the inventory before applying it. Named direct adapters use the same
private gateway. A static repository gate binds each private call's literal identifier to its
lexical owner and requires the discovered inventory to equal the constant. The identifier is an
architectural compatibility control, not a security credential: importing a private function and
spoofing its string is unsupported, and frame inspection is deliberately avoided. The gate covers
supported direct imports, declarations, re-exports, and assignments; reflective dynamic import,
`eval` / `exec`, and deliberate runtime metadata forgery are outside this non-security contract.

The wire rule is explicit:

```python
def to_dict(
    self,
    exclude: Collection[str] | None = None,
    *,
    mode: Literal["python", "json"] = "python",
) -> dict[str, Any]: ...
```

- `Undefined` and `Unset` are omitted from this application/wire projection only; omission does not
  make the object eligible for a durable identity.
- `None` is emitted as `None`/JSON `null`.
- Enum conversion, paths, timestamps, UUIDs, and nested models use the selected internal
  serialization adapter; individual models do not hand-write a second recursion. Pydantic values
  use their JSON-mode serializers. Raw bytes remain rejected until D7 defines their versioned
  durable representation.
- JSON projection rejects non-finite numbers instead of allowing a serializer to turn them into a
  `null` indistinguishable from explicit `None`.
- Deserialization never guesses `Unset` from `null`. A missing key and a present null key remain
  distinguishable.
- Omitting `Spec.base_type` stores `Undefined`; explicit `Spec(None)` is invalid. Legacy
  `FieldModel(annotation=None)` is normalized to `Unset` only at that adapter boundary.
- Omission belongs to the declaring model's projection. Code must call `to_dict(mode="json")`
  before handing an unresolved lightweight declaration to the raw JSON encoder; a raw dataclass
  traversal has no field-owner contract and fails on a nested sentinel rather than inventing one.
- `Spec.metadata` entries are nested values, not independently declared `Spec` fields. A sentinel
  stored inside `Meta.value` therefore fails closed until the caller resolves or excludes that
  metadata entry; core projection does not silently drop a default, validator, or other contract.
- Core JSON projection does not invent a wire identity for a resolved Python `type`, validator, or
  default factory. Those values fail closed until a D5 target adapter materializes them or D7
  encodes a versioned `CallableRef`.
- Patch/update APIs may use `Unset` to mean “leave unchanged”; create APIs resolve every required
  `Unset` before crossing their owner boundary.
- A persisted or signed snapshot uses D7's distinct strict `to_snapshot(require_resolved=True)`
  surface, contains no sentinel, and raises a typed resolution error naming every unresolved
  `Unset` field path.

This gives provider inheritance, optional MCP lists, permission profiles, schema defaults, and
Run snapshots the same absence semantics. A surface that needs a fourth state defines a domain
enum rather than reinterpreting a sentinel.

### D2 — `Params` is immutable configuration and `DataClass` is mutable context

`Params` and `DataClass` share field discovery, default application, validation, and
serialization mechanics through private helpers. They differ deliberately in mutability and
hashability.

Target constructor behavior is equivalent to dataclass construction:

```python
@dataclass(frozen=True, slots=True, init=False, eq=False)
class Params:
    def __init__(self, **kwargs: Any) -> None: ...

@dataclass(slots=True)
class DataClass:
    def __post_init__(self) -> None: ...
```

For each declared field, in declaration order:

1. use the supplied keyword when present;
2. otherwise call its `default_factory` once when one exists;
3. otherwise use its declared literal default;
4. otherwise use `Unset` only when `prefill_unset=True`;
5. otherwise leave it `Undefined`;
6. when `strict=True`, reject a remaining sentinel with a field-qualified error.

Unknown keywords are rejected before any factory runs. A factory that raises propagates its
exception without leaving a partially returned object. Factories are never executed at class
definition time or canonical-serialization time.

The ownership rule is:

- `Params`: immutable configuration, registration, dispatch policy, permission policy,
  `EntitySpec`, `RunSpec`, and adapter options;
- `DataClass`: mutable invocation context, accumulating evidence, counters, and transient
  execution state;
- Pydantic model: validated public/wire DTO when Pydantic behavior is part of the boundary;
- `Element`: runtime object that actually needs LionAGI identity, creation time, and polymorphic
  envelope;
- plain dataclass: local implementation detail with none of the substrate behavior.

`DataClass` is unhashable unless a concrete frozen subclass supplies an explicit immutable
structural key. The base never promises hashability for mutable state.

### D3 — Declaration order is canonical

Field order comes from `dataclasses.fields(cls)` and `Operable.__op_fields__`, never a set or
mapping created along the way.

The compatibility and ordered APIs are distinct:

```python
@classmethod
def field_names(cls) -> tuple[str, ...]: ...

@classmethod
def allowed(cls) -> frozenset[str]: ...  # membership compatibility only

class Operable:
    def get_specs(
        self,
        *,
        include: Collection[str] | None = None,
        exclude: Collection[str] | None = None,
    ) -> tuple[Spec, ...]: ...
```

`to_dict()` iterates `field_names()`. `get_specs(include=...)` treats include as membership and
filters the stored tuple, so output order is declaration order regardless of whether the caller
passed a set, list, or tuple. `exclude` does the same. Supplying both remains an error. Unknown
names are reported in deterministic sorted order.

Composition is left-biased and explicit:

```python
def compose(*operables: Operable, name: str | None = None) -> Operable: ...
```

- specs appear in operand order and within each operand's declaration order;
- duplicate declared names are rejected with both source positions;
- multiple unnamed specs are permitted;
- an adapter requiring names rejects unnamed specs at materialization time;
- no implicit alphabetical sort occurs;
- a domain that needs a different order creates an explicit reordered `Operable`, making the
  semantic change visible in its hash and review diff.

Canonical JSON sorts mapping keys only inside values whose mapping order is not semantic. It does
not sort declared field arrays, index key arrays, hook stages, policy chains, or graph edges whose
order carries meaning.

### D4 — Equality and hash use one structural projection

> **[Amendment 1](#amendment-1-2026-12-31-equality-is-pythons-and-any-class-may-set-the-two-flags) replaces this decision for 2.0.**

`Params`, `Spec`, `Meta`, and immutable registry values expose one private recursive projection.
It separates three questions that raw Python tuples conflate: whether two values are structurally
equal, whether the live graph is safe to hash, and whether retaining a key can safely share a
materialized cache entry:

```python
@dataclass(frozen=True, slots=True)
class _StructuralKey:
    value: Hashable
    hash_safe: bool
    cache_stable: bool

def _structural_key(value: Any) -> _StructuralKey: ...
def _try_stable_cache_key(value: Any) -> _StructuralKey | None: ...

def __eq__(self, other: object) -> bool:
    return type(self) is type(other) and self._key() == other._key()

def __hash__(self) -> int:
    return hash(self._key().require_hashable())
```

The projection rules are:

- every scalar carries an exact type tag, so `True`, `1`, and `1.0` are distinct; floats use their
  IEEE-754 bits, including signed zero and NaN payload; integers use width-minimal two's complement
  rather than their digits, because the interpreter caps integer-to-string conversion and a
  declaration must compare rather than raise; `Ellipsis` remains an immutable singleton;
- exact `dict` values become key/value projections sorted by framed structural order tokens, while
  a mapping of any other type is opaque, because nothing about a `Mapping` implementation says
  whether `items()` is all of it; lists and tuples preserve order and retain their different
  collection kinds; sets and frozensets are sorted by those same tokens and retain their different
  kinds;
- a live `dict`, `list`, or `set` remains structurally comparable but makes its owner unhashable
  and cache-ineligible. A tuple or frozenset is safe only when every descendant is safe. This
  prevents a shallow-frozen `Params` from changing hash after a nested mutation. User collection
  subclasses remain opaque because they can attach or expose additional mutable state;
- enums include their concrete enum type and canonicalized value;
- typing forms recurse through their arguments; the interpreter-owned parameter list exposed by
  `Callable[[...], result]` is normalized as immutable syntax rather than mistaken for user state,
  and the available public `Any`/`NoReturn`/`Never`/`Self`/`LiteralString` singletons have explicit
  tags across their different Python 3.10–3.14 runtime representations;
- the closed stdlib `pathlib` concrete types and exact `UUID` are recognized immutable value
  atoms: their concrete type is part of the key, POSIX path parts retain case, and Windows path
  parts use the case-lowering of path equality. User subclasses remain opaque/cache-ineligible
  because they may add mutable state;
- dataclass owners include exact concrete type identity and their declared fields; mutable
  dataclasses and Pydantic models are structurally comparable but not hash/cache-safe;
- callables compare and hash by identity, and the key holds that identity weakly wherever the
  runtime permits a weak reference, so a key can be kept without keeping its target alive. The
  hash is the address taken while the target was alive and stays usable after it dies; equality
  requires both referents to be live, so an address the interpreter has reused cannot collide with
  a dead entry. Plain functions and types are cache-stable because identity is a sound key for
  them; bound methods, partials, and callable instances are never cache-stable, because sharing
  would retain mutable receiver state. Their unordered runtime ordering token uses identity, never
  the writable `__module__` and `__qualname__` presentation attributes;
- unsupported unhashable opaque values compare by identity and raise
  `UnhashableStructuralValueError` with their path when a hash is requested; cycles fail with the
  same typed path error. Cache admission converts that error into an uncached materialization,
  never a user-visible construction failure.
- the two Lion sentinels are recognized by exact singleton identity, never by spoofable module or
  class names;
- unsupported hashable opaque values also compare by identity and are cache-ineligible: arbitrary
  user hash/equality implementations are not treated as proof of recursive immutability.

The substrate no longer calls the public compatibility hashes in `lionagi/ln/_hash.py`, whose
unrecognized-value path renders through `str(item)` and then `repr(item)`. Those public helpers
remain available for audited compatibility consumers until their own migration; D4 deletes the
substrate dependency, not the public API.

Hash equality is never used as object equality. Equal objects must hash equal; unequal objects
may still collide without becoming equal. Structurally equal values containing mutable containers
are both unhashable; the Python equal-hash invariant therefore does not license a mutable content
hash.

The same projection owns declaration-cache admission. `Spec` and `FieldModel` share one bounded
annotation cache keyed by the exact whole declaration; effective sentinel/nullable policy is
applied atomically only on a miss. Stable Pydantic model declarations use the same atomic
get-or-create contract, so concurrent callers receive one class identity. The materializer uses
the runtime's uncached `typing._AnnotatedAlias` constructor behind one private compatibility
function because public
`typing.Annotated[...]` has its own equality-based global cache and can return the wrong origin for
custom metaclasses. Python 3.10–3.14 contract tests pin that isolated private dependency. Pydantic
model keys include adapter-class identity, base-model identity, model name, the final ordered
declaration projection, and documentation; the already-projected spec order makes raw
`include`/`exclude` selectors redundant. A separate bounded stable-declaration projection cache
keeps those recursive checks off hot cache-hit paths. Its entries copy the projected primitives in
and hold them for as long as the entry lives, so an entry count alone would leave the retained
bytes unbounded. Admission therefore also has a projected-size ceiling
(`LIONAGI_STRUCTURAL_CACHE_VALUE_LIMIT`) measured on the ordering token, which already frames every
descendant's token and so accumulates without any branch having to remember to report its own size.
A token that stands for identity rather than content is the one case that ceiling cannot price, and
weak identity is what bounds that branch: the entry cannot outlive what the token stands for.
Exceeding the ceiling withholds caching only: the value stays structurally comparable and hashable,
because retention is never a correctness question. Field-layout, sentinel-policy, and
sentinel-singleton caches likewise wrap class objects in identity keys so permissive metaclass
equality cannot cross-wire their values.

One residual is deliberate and bounded. This cache is keyed on the declaration instance, and a
frozen dataclass declared with `slots=True` cannot be weakly referenced, so its entry has to hold
it and holds whatever it refers to along with it. Declining to store those instances instead costs
roughly an order of magnitude on the projection of every such declaration, measured on `Spec`, so
they are stored under a narrower rule: an instance is admitted only when each of its
identity-keyed components is already held alive elsewhere under its own name, which is checked by
resolving `__module__` and `__qualname__` back to the same object. Closures, lambdas, and `type()`
results fail that check and keep their holders out of the cache. A component reached through a
wrapper counts: every projection that rebuilds its key from a child value carries the child's
result forward, so an `Enum` member value, a mapping value, or a model field cannot hide one. What the rule does not cover is a
callable that satisfies it at admission and is unbound afterwards, since a name can be withdrawn
and a cache entry outlives the binding. Such a callable stays alive until its entry is evicted,
which is bounded by `LIONAGI_STRUCTURAL_CACHE_SIZE`. Instances that can be weakly referenced carry
no residual at all, and neither do the field-layout, sentinel-policy, and sentinel-singleton
caches, whose keys are the projections rather than the instances.

The annotation and model caches are keyed on projections too, and that alone does not bound them:
each entry holds a built annotation or model, and a built value refers to the declaration's own
callables. A weak key stays resolvable because the entry's own value keeps its referent alive, so
the entry outlives the name the callable was reachable under. Their shared admission gate therefore
reads the same pin flag the projection cache reads and declines to key anything that pins. A
declaration carrying a closure or a `type()` result is rebuilt on each use rather than cached,
which is the cost the narrower rule above already accepts elsewhere.

**The decoration contract is part of this decision.** The base implementations above are reachable
only when a subclass does not shadow them, and today's subclasses decide that by accident. A
`@dataclass(frozen=True)` subclass of `Params` generates its own `__eq__` and `__hash__` and those
win over the base ones. Two equality semantics are therefore live in the package at once, selected
by a decorator argument:

| Subclass decoration | `__eq__` in force | Observable behavior |
|---|---|---|
| `@dataclass(frozen=True)` (default `eq=True`) | dataclass-generated | field-tuple equality requiring the same class; `hash()` raises `TypeError` when any field value is unhashable, including values the base `__hash__` handles |
| `@dataclass(frozen=True, eq=False)` before D4 | inherited `Params.__eq__` | hash equality; two *different* `Params` subclasses holding equal fields can compare equal |

Neither column is what D4 specifies. The decision is therefore:

- `Params`, `Spec`, and `Meta` subclasses declare `eq=False` so the structural implementations are
  the ones in force, and the structural `__eq__` compares concrete type first, which closes the
  cross-subclass equality shown in the second row;
- the house-rule gate in D8 fails a subclass of these bases that is decorated with `eq=True` or
  that defines its own `__eq__` or `__hash__` without declaring an override reason;
- the audit that precedes the `HashableModel` split covers `Params` subclasses too, because a
  subclass that relies on the first row's same-class requirement changes behavior when the
  structural implementation takes over.

The closed consumer inventory contains seven `DataClass` types and ten `HashableModel` types,
all mutable; there are no immutable concrete models to split into a new hierarchy. Both bases
declare `__hash__ = None`. `DataClass` retains exact-concrete-type public-field structural
equality for subclasses declaring `eq=False`; message dataclasses retain their generated equality.
`HashableModel` remains available under its existing import paths and name, with its Pydantic
equality and serialization behavior. The name is a compatibility spelling, not a hashability
promise. Removing or renaming it is deferred; this migration adds no deprecation warning shim.
A frozen `HashableModel` subclass gets Pydantic's generated hash of its field values, so it
hashes only when every field value does: a tuple field hashes, a list or dict field raises.

No intentional production set or dictionary-key consumers were found. `to_list()` groups
`DataClass` values that keep the base equality by a transient hash of their declared field state
and a value whose class defines its own equality by its own hash, and confirms identity-first
equality in both directions inside each group and against the kept values of the other kind that
could not be keyed, so a pair either side's equality calls equal is one value whichever value
arrived first. Two values whose hashes differ are never compared, so equal values of a type whose
`__eq__` crosses kinds without a matching `__hash__` are both kept, exactly as a `set` would keep
them; a non-transitive `__eq__` can still make the result depend on the order the values arrive
in. A value whose field state cannot be hashed is compared with the kept values that define their
own equality and stays separate unless it is the same object or a kept value's own equality calls
it equal. A value whose own hash raises `TypeError` reports itself unhashable, as a `set` reads
it, and is compared by identity and equality, and so does a value whose hash reaches a
`memoryview` that reports itself unhashable with `ValueError` because it is writable, holds a
non-byte format or has been released; any other error from a value's own `__hash__`,
such as reading a deleted field or descending into a cycle without end, is a defect in that hash
and propagates. A `DataClass` value is never compared with a plain mapping; the two are
deduplicated in separate branches. Equality-only values are compared pairwise, so a list of n such
values costs up to n*(n-1)/2 comparisons. The four operation DTOs at their shared listable-field
validator key each value they can and compare it inside its key's group, and compare a value they
cannot key with every kept value; a pair whose equality gives no single truth value, or raises
`AttributeError`, `RecursionError`, `TypeError`, `ValueError` or an unhashable-structural error,
stays two values.
Generic mapping, Pydantic, and msgspec deduplication retains its existing transient hash buckets
and confirms equality inside each bucket; a value whose contents give no structural hash (a
cycle, which the content key reports as `TypeError` whether the value is a container or a
struct or model whose own serializer detects it, or an acyclic value nested past the recursion
limit, which the keying catches) is compared with every kept value of those kinds, bucketed
ones included, and each bucketed value is also compared with those, while a serializer's other
`ValueError` propagates. Mutable operation outputs may be opaque values whose equality
does not match their representation, so that boundary cannot use a content hash.
Arbitrary default-field declarations remain fresh, validator functions have stable identities, and
the six named lazy field constants retain singleton identity. Container keys must instead be stable
identifiers; changing a mutable value after admission cannot repair container membership.

### D5 — `Spec` and `Operable` are the only neutral declaration vocabulary

> **[ADR-0163](ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md) D1 proposes** that both leave, and that a form is
> declared with a pydantic class.

`Spec` continues to describe one logical field:

```python
Spec(
    base_type,
    name="run_id",
    nullable=False,
    default=...,
    validator=...,
    metadata=(...),
)
```

`Operable` continues to describe one ordered collection of fields. Neither imports Pydantic,
SQLAlchemy, StateDB, Studio, or a provider SDK merely to store the declaration.

Domain information is namespaced metadata interpreted by an adapter. Common metadata remains
limited to framework-neutral meaning. For example, the persistence adapter may interpret:

```text
storage.column_name
storage.physical_type.sqlite
storage.physical_type.postgresql
storage.primary_key_position
storage.foreign_key
storage.bind_codec
storage.result_codec
```

Those keys do not make `Spec` itself a SQL column. A policy adapter may interpret a different
namespace, and an external-hook adapter another. Unknown namespaced metadata is preserved by the
neutral layer and either rejected or ignored according to the chosen adapter's closed contract.

The materialization seam is:

```python
class SpecAdapter(Protocol[OutputT]):
    def materialize(self, declaration: Operable, /, **options: Any) -> OutputT: ...
```

Concrete adapters own validation needed by their target:

- Pydantic adapter rejects unnamed fields and emits `FieldInfo`/model types;
- persistence adapter combines an `Operable` with immutable `EntitySpec` table/index/codec
  parameters and emits SQLAlchemy objects;
- wire adapter emits a versioned JSON-compatible DTO/schema;
- policy adapter compiles a neutral policy declaration for a concrete harness/provider.

`FieldModel` and `OperableModel` remain compatibility materializations during migration. New
architecture does not extend them as a parallel declaration stack. Production users such as
ReAct migrate to the neutral declaration plus adapter before the compatibility models are
deprecated.

**Observed field collision during migration.** Consider a base with `prefix: int = 0` and
`value: int = Field(10, alias="inherited")`. Declare the same integer field `value` as
required with alias `declared` and a validator that increments the parsed value.

| Builder | Field in the result | Input | Dump with aliases |
| --- | --- | --- | --- |
| `OperableModel.new_model` | Required, alias `declared` | `{"declared": "4"}` | `{"prefix": 0, "declared": 5}` |
| `PydanticSpecAdapter.create_model` | Default 10, alias `inherited` | `{"inherited": "4"}` | `{"prefix": 0, "inherited": 5}` |

Both builders run the declared validator on supplied input. Filtering out the declaration
retains the inherited field without that validator. These observations describe the two
existing paths. **Precedence remains undecided until adoption of the target materializer.**

See `test_base_collision_tracks_the_field_and_validator_independently` and
`test_filtering_a_collision_retains_the_base_without_the_declaration_validator` in
`tests/adapters/test_legacy_declaration_characterization.py`.

#### Amendment to D5 for ordered validators

**Status: Accepted.** The two builders used to pass a list as a single callable and
raise `TypeError` during model construction. Both declaration APIs already accepted a
list. Rejecting that input would have narrowed the existing declaration contract.

For `OperableModel.new_model` and `PydanticSpecAdapter.create_model`, the effective
`validator` value on a selected field can be a callable or a list of callables. Keep the
existing single-callable behavior. An empty list contributes no validator. For a list,
register one ordinary Pydantic after-validator per position, even if two positions hold
the same function. Use the field's declared name, never its alias. Run the functions
in declaration order after type validation. Pass each return value to the next function.
Stop that field's chain on the first failure. Preserve Pydantic's error location, type
and message and the existing rules for defaults.

Consider an integer field named `value` with `validator=[increment, double]`.
`increment` adds one or raises `ValueError("negative input")` on a negative value.
`double` multiplies its input by two.

| Input | Calls in order | Outcome |
| --- | --- | --- |
| `"2"` | `increment(2)`, `double(3)` | `6` |
| `-1` | `increment(-1)` | `(("value",), "value_error", "Value error, negative input")` |
| `"abc"` | None | Integer parsing fails |
| `"2"` with the field excluded | None | No declaration validator for that field |

Use `{field_name}_validator_{index}` with a zero-based index for each list entry.
Here the keys are `value_validator_0` and `value_validator_1`. Reserve all declared
field names, inherited members and existing single-callable keys first. Allocate list
keys in field declaration order, then in list index order. If a key is taken, append
underscores until it is free and reserve the resulting key. Keep single-callable
keys unchanged and mutable metadata out of the model cache. See Pydantic's [validator ordering](https://docs.pydantic.dev/latest/concepts/validators/#ordering-of-validators)
and [dynamic model construction](https://docs.pydantic.dev/latest/concepts/models/#dynamic-model-creation).

A single list is distinct from repeated metadata keys. For repeated legacy keys, only
the last effective validator entry contributes to the model. `Spec` continues to reject
duplicate keys. `Spec` and the `FieldModel` keyword form reject noncallable members
with `ValueError` at declaration time.
A list assigned directly on a legacy object is unchanged by this amendment and is
not covered by its checks. Standalone predicate helpers and precedence between
base and declared fields remain outside its scope.

#### Amendment to D5 for adapter imports

**Status: Accepted.** Both entry points below must work in a fresh interpreter with
`lionagi.models` and all of its submodules unavailable. Keep their current signatures.

| Operation | Target owner | Legacy callers |
| --- | --- | --- |
| `PydanticSpecAdapter.create_field(spec)` | The Pydantic adapter converts the selected `Spec` directly to `FieldInfo` | `FieldModel.create_field` calls the same function |
| `PydanticSpecAdapter.create_model(op, model_name)` | The same adapter combines selected fields and their validators in a target-owned builder | `models._build_model` keeps a wrapper over that builder |

Importing the adapter alone already worked without the legacy layer, but each
invocation loaded that layer from inside the method. Removing the dependency lets
neutral callers materialize a field or a whole model independently. The future `materialize` entry point must satisfy the
same boundary. Compatibility callers may still import the legacy wrappers, which
delegate toward the adapter. Preserve existing golden outputs during this change.
Handle the schema's extra `name` and base-field precedence in separate decisions.

### D6 — Registries are explicit immutable snapshots

A declaration module exports values. It does not mutate the active registry when imported.

```python
@dataclass(frozen=True, slots=True, init=False, eq=False)
class Registry(Params, Generic[ItemT]):
    name: str
    items: tuple[ItemT, ...]
    version: str | UnsetType = Unset

    @classmethod
    def compose(cls, *fragments: RegistryFragment[ItemT]) -> Registry[ItemT]: ...
```

Composition occurs at a named application boundary:

```python
entity_registry = EntityRegistry.compose(core_state_entities, studio_entities)
hook_profiles = ExternalHookProfiles.compose(builtin_profiles, enabled_plugin_profiles)
tool_catalog = ToolCatalog.compose(builtin_tools, selected_mcp_tools)
```

Exact semantics:

- fragment and item order are explicit and stable;
- duplicate canonical keys fail with both owners named unless the registry type declares a
  versioned override rule;
- an override is recorded in the registry snapshot and its canonical hash;
- optional modules contribute a fragment only when the composition root enables them;
- querying an uncomposed optional fragment cannot import that feature implicitly; it raises the
  missing-feature error ADR-0122 D4 defines, so neither record assumes the other supplies it;
- a registry snapshot is immutable and safe to attach to a Run or schema plan;
- dynamic plugin enablement produces a new snapshot/version; it does not mutate a snapshot being
  used by an in-flight operation;
- module reload does not duplicate registrations because imports do not register.

This rejects decorator-driven global self-registration for schema, hooks, providers, and tools.
Decorators may tag declarations; the composition root must still collect an explicit declared
set.

The shape already exists in the package and is the reference implementation for this decision.
`lionhub/src/lionhub/state/lifecycle/policy.py` builds `DEFAULT_REGISTRY` through an explicit
`build_default_registry()` that names each policy it composes rather than collecting whatever
imported itself. Migration of the remaining registries is an alignment with that module, not an
invention, and a reviewer comparing a proposed registry against it has a concrete standard to
compare to.

### D7 — durable snapshots are distinct from wire serialization and runtime hash

`to_dict()` remains an omission-oriented application/wire projection. Durable schema, policy,
registry, plan, and Run identities use a separate strict surface:

```python
@dataclass(frozen=True, slots=True, init=False, eq=False)
class SnapshotEnvelope(Params):
    domain: str
    contract_version: str
    payload: JsonValue

def to_snapshot(value: Any, *, domain: str, contract_version: str,
                require_resolved: bool = True) -> SnapshotEnvelope: ...
def canonical_bytes(snapshot: SnapshotEnvelope) -> bytes: ...
def canonical_digest(snapshot: SnapshotEnvelope) -> str: ...  # sha256-v1
```

`require_resolved=True` rejects every nested `Unset` with its field path. `Undefined` is omitted
only because the field is outside that projection; `None` remains explicit JSON null. The envelope
contains a namespaced domain and contract version so identical payloads in different authorities
do not share an accidental identity. `canonical_bytes` is UTF-8 canonical JSON through LionAGI's
internal serializer: mapping keys sorted by encoded key, semantic sequences preserved, no NaN or
non-finite numbers, and normalized versioned adapters for timestamps, paths, enums, bytes, and
identifiers. `canonical_digest` is lowercase SHA-256 over those exact bytes and records algorithm
`sha256-v1` beside every persisted reference.

Python `_structural_key()` and `__hash__` remain runtime equality/container mechanics. Their
integer result is never serialized, persisted, signed, compared across processes, or used as a
schema/policy/plan identity.

Raw callable objects are forbidden in durable declarations. Runtime-only `Spec` values may retain
callable identity semantics, but any validator/codec/compiler function that contributes to a
snapshot is an immutable `CallableRef(namespace, name, version, implementation_digest)` resolved
through an explicit registry. Missing, ambiguous, or digest-mismatched resolution fails before
materialization; importing a module path is not itself proof of the referenced implementation.

### D8 — Determinism and house rules are executable gates

The foundation suite adds the following required matrices.

**Defaults and absence**

- literal default, default factory, supplied value, `Unset`, `Undefined`, and explicit `None`;
- factory called once per instance;
- strict and compatibility serializer modes;
- nested path in unresolved-sentinel errors.

**Order and canonical serialization**

- include/exclude passed as list, tuple, set, and frozenset yields declaration order;
- composed Operables retain operand order;
- separate processes with at least four `PYTHONHASHSEED` values emit byte-identical canonical
  bytes and equal `sha256-v1` digests for schemas, policies, and registries;
- intentional reorder changes the canonical digest;
- unresolved nested `Unset`, a raw callable, and a mismatched `CallableRef` digest each fail strict
  snapshot construction before bytes are emitted.

**Equality/hash**

> **[Amendment 1](#amendment-1-2026-12-31-equality-is-pythons-and-any-class-may-set-the-two-flags) replaces this list for 2.0.**

- equal dictionaries with different insertion order produce equal `Meta` values, while both
  remain explicitly unhashable because the live dictionaries are mutable;
- unequal values remain unequal even under an injected hash collision;
- immutable sequences and frozensets produce equal runtime hashes for equal projections within a
  process; mutable dict/list/set descendants make `Params`/`Meta`/`Spec` unhashable;
- mutable `DataClass` and mutable Pydantic models are unhashable after their consumer migration;
- a machine-readable closed inventory records all mutable family members, mutation evidence,
  and consumer locations; static inheritance/alias and hash-authority checks reject unlisted
  descendants and explicit or generated mutable hashes, while runtime tests reject hash, set,
  and dictionary-key admission before and after supported mutation;
- callable metadata retains identity semantics;
- unsupported opaque mutable metadata fails explicitly;
- `True`, `1`, `1.0`, signed zero, sentinel states, enum types, and custom-metaclass type identities
  remain distinct where their typed runtime meaning differs;
- annotation/model caches reuse repeated stable declarations, bypass mutable/bound-method values,
  and never cross-wire adapter, `Spec`, or base-type subclasses;
- two different subclasses of one base holding equal field values are unequal, which is the
  cross-subclass equality the pre-migration `eq=False` decoration admits;
- a subclass of `Params`, `Spec`, or `Meta` decorated `eq=True`, or defining `__eq__` or
  `__hash__` outside the three base authorities, fails a closed static check rather than silently
  selecting generated implementations;
- `none_as_sentinel` and `empty_as_sentinel` are set only from call sites named in D1's
  enumerated list, and a diff that sets either elsewhere fails.

**Adapter separation**

- importing `lionagi.ln.types` does not import Pydantic, SQLAlchemy, StateDB, Studio, provider
  SDKs, or CLI modules;
- neutral declarations round-trip through internal serialization only;
- target-specific validation occurs only when the corresponding adapter is invoked;
- no new raw `asyncio`, `json`, schema-library, or serialization helper is introduced outside the
  approved `lionagi.ln` seams.

**Compatibility**

- existing public imports remain during their declared window;
- current Pydantic output is characterized before adapter replacement;
- persisted/wire payload fixtures are dual-read before old forms are removed;
- a migration that changes canonical bytes increments the owning contract version.

**Acceptance checks for the D5 amendments**

- For [validator lists](https://github.com/ohdearquant/lionagi/issues/5665), exercise
  both builders. Pin the examples above, empty and single-element lists, repeated
  functions, same-named functions, aliases, generated-key collisions, the existing
  single-callable case, repeated legacy keys and the mutable metadata cache bypass.
  Check these three namespace cases in both builders.
  - A base field and a derived field named `value` each have a validator at index
    zero. The base keeps `value_validator_0` and the derived key is
    `value_validator_0_`. This check concerns the namespace only.
  - Fields `left` and `right` share an alias. Their first list keys are
    `left_validator_0` and `right_validator_0`.
  - A field named `value_validator_0` is declared after `value`. Its name is
    reserved, so the first list key for `value` is `value_validator_0_`.
- For [construction imports](https://github.com/ohdearquant/lionagi/issues/5666), use
  four fresh processes. Test neutral declaration construction, adapter import,
  field construction and model construction independently. Install the import
  blocker before the first package import. Check both attempted and completed imports
  so a caught exception cannot hide an import. Use the existing neutral import
  exclusions for the first process. For the other three, block `lionagi.models`
  and its descendants while allowing Pydantic. With `Spec(int, name="value", default=2)`,
  assert a field default of `2` and a model instance with `value == 2`.

## Implementation sequence

1. Add failing characterization tests for current defaults, unnamed specs, selection order,
   equality/hash, mutable hashing, and import boundaries.
2. Introduce shared field/default discovery and structural-key helpers without changing public
   signatures.
3. Fix `Params` defaults and ordered serialization; add `field_names()` while retaining
   `allowed()` as membership compatibility.
4. Fix `Operable` selection and unnamed-spec handling; remove set conversion from model
   materialization.
5. Correct `Meta`/`Spec` equality and hash; inventory and split mutable `HashableModel` users.
6. Move production callers from `OperableModel` to neutral declarations and adapters.
7. Introduce explicit registry fragments at composition roots.
8. Land strict snapshot envelopes, canonical bytes/digest, and versioned CallableRef resolution.
9. Only then allow ADR-0118 schema hashes, harness policy snapshots, dispatch policies, and Run
   contracts to depend on these primitives.

No schema, permission, or Run migration may quietly bundle steps 1-5. The foundation changes
have a high fan-in and receive their own compatibility review.

## Consequences

- New architecture reuses LionAGI's own concepts rather than adding frozen dataclass and Pydantic
  forests beside them.
- Schema hashes, policy snapshots, and generated API contracts become reproducible across
  processes.
- Absence and inheritance stop changing meaning between AgentSpec, MCP scope, provider config,
  StateDB patches, and frontend payloads.
- Explicit registry composition makes optional loading and test isolation possible.
- Some existing accidental behavior changes: defaults begin working, unnamed specs stop
  colliding, and include selection becomes declaration-ordered. Those changes require targeted
  compatibility tests and release notes even though they are bug fixes.
- Mutable models lose convenient hashing. Code relying on that unsound behavior must use stable
  identity or an immutable snapshot key.
- Adapters become slightly more explicit at call sites. That cost buys a dependency boundary and
  prevents storage/provider details from entering `ln.types`.
- Reversal would be expensive after schema and policy hashes are persisted, so canonicalization
  is versioned from its first durable use.

## Alternatives considered

### Leave the primitives as convenience helpers and create new architecture-specific models

This minimizes immediate changes to high-fan-in code. It also creates parallel absence,
serialization, ordering, equality, and adapter rules in every ADR. That is the current failure
mode at a new layer and was rejected.

### Port the Krons type and schema files

Krons demonstrates useful metadata and adapter composition. Executed probes found the same
set-order and mutable-hash hazards, plus validation bypass caused by custom construction. A bulk
port would import defects and PostgreSQL assumptions while obscuring which LionAGI contract was
chosen. Patterns are referenced; files are not copied.

### Use Pydantic models for every declaration and runtime context

Pydantic gives strong public validation and JSON Schema emission. It also makes the lowest layer
framework-dependent, encourages mutable models to masquerade as immutable specs, and does not by
itself define deterministic registry composition or storage semantics. Pydantic remains a
materialization target.

### Use ordinary frozen dataclasses and `dataclasses.asdict`

This would honor defaults and order, but it collapses sentinel and codec behavior, recursively
copies values with no versioned wire policy, and provides no common adapter/registry contract.
The existing types are retained and corrected instead.

### Self-register declarations at import time

Self-registration is terse and works in a monolithic eager import. It makes schema and policy
contents depend on optional imports, plugin order, test history, and module reload. That is
incompatible with deterministic hashes and conditional loading, so explicit composition wins.

### Sort every collection before hashing

Sorting masks nondeterminism but destroys semantic order for fields, interceptor stages, index
keys, and graph edges. Only semantically unordered mappings and sets are canonical-sorted; ordered
declarations retain their order.

## Notes

The word “BaseModel” is intentionally absent from the foundational ownership table. LionAGI may
continue to export Pydantic's `BaseModel`, but it is a framework type, not the architectural base
for configuration, mutable execution state, identity, schema declarations, and persistence rows
all at once.

## Amendment 1 (2026-12-31): equality is Python's, and any class may set the two flags

**What was there.** D4 gave `Params`, `DataClass`, `Meta` and `Spec` an equality of their own: each value was first rewritten into a tagged, sorted key,
and the keys were compared. `lionagi/ln/_structural.py` did that, with a cache of 10,000 keys, a limit on their size and two environment variables. It was
made for what stood on it: the hash of a schema, composed registries and the cache of `Spec`. None of them is in 2.0
([ADR-0165](ADR-0165-what-three-earlier-records-mean-for-2-0.md) D1, D2; [ADR-0163](ADR-0163-one-spec-and-operable-and-the-operations-on-the-runtime.md)
D1). What was left compared two messages and removed duplicates from a list. The cache never kept a `Params` or a `DataClass`, because it asked for a weak
reference and neither can have one. So every `==` built both keys again.

D1 let only the classes on a list inside lionagi set `none_as_sentinel` and `empty_as_sentinel`. Both are public fields of the public `ModelConfig`, and a
class of a program that set one got a `ValueError`.

**D9. Two values are equal when they are of one class and their fields are equal.** That is the whole rule, for `Params`, `DataClass` and `Meta`.

- **Equal** is what Python says of the fields. `Params(1)` equals `Params(1.0)` and `Params(True)`, as the numbers do, where 1.x told them apart. The
  comparison stops at the first field that differs. When two fields can not be compared, as two arrays, `==` raises what they raise.
- **A hash** is the hash of the class and the fields. A field that has none gives Python's own `TypeError`, where there was an
  `UnhashableStructuralValueError`. A `DataClass` has no hash, as before.
- **A subclass** may let `@dataclass` write its equality. Both say the same, so the rule of D4 that a subclass declares `eq=False` is gone, with the check
  of D8 that held it.
- **Duplicates.** `to_list(unique=True)` keeps the first of each group of equal values, in order. A value with a hash is looked up. One without is compared
  with the others that have none, so a list of n such values costs up to n*(n-1)/2 comparisons. Two values that can not be compared, such as two arrays, are
  both kept. An error of a value's own `__hash__` is raised unless it is a `TypeError` or a `ValueError`. The requests and results of an answer are listed by
  the same function.
- **The two flags** may be set by any class, and a subclass inherits them. `is_sentinel(value)` and `not_sentinel(value)` know `Undefined` and `Unset` and
  take nothing else.
- **`hash_obj`** gave `to_list` its keys and is now for programs alone. It gives equal contents one int. Two equal dicts with the keys `1` and `"1"`
  had two, by the order they were filled in. A value that holds itself is a `TypeError`, a pydantic model too. What it, `to_list` and `alcall` did for a `Struct` of msgspec is gone: to them it is an object like any other, and `import lionagi` no longer
  loads msgspec where it is installed.

| Name | Use instead |
| --- | --- |
| `UnhashableStructuralValueError` of `lionagi.ln` and `lionagi.ln.types` | `TypeError` |
| `none_as_sentinel=`, `empty_as_sentinel=` of `is_sentinel` and `not_sentinel`, which refused `True` | nothing |
| `LIONAGI_STRUCTURAL_CACHE_SIZE`, `LIONAGI_STRUCTURAL_CACHE_VALUE_LIMIT` | nothing: there is no cache |
| `strict=` of `hash_obj` | leave it out: it hashed a copy, with the same result |
| `LazyInit` of `lionagi.ln`, which only these modules used | `functools.cache` |
| `forget` of `BoundedLRUCache`, which only the cache of keys used | `weak_values=True`, which drops an entry with its value |

They have rows in the guide, and a release of 1.x warns of the names and of `strict=` before the final 2.0.0 (ADR-0145 D3).

**What it costs.** Comparing two `Params` takes 0.2 microseconds where it took 21. A list of up to some hundred values without a hash is cleared of
duplicates faster than before. Past that the pairs add up: 1,000 different dicts take 6 ms where they took 2, and 3,000 different `DataClass` values 0.6 s
where they took 35 ms. lionagi does this for the tool calls and instructions of one answer. A program with thousands of values gives each a hash, or keys
them itself.

**What of D1, D4 and D8 still holds.** The three absent states and how each is written. A mutable value has no hash, and values of two classes are never
equal. Declaration order, and the checks of D8 on defaults, order and imports.

- **Violated when**: two values of one class with equal fields are unequal; a class outside lionagi is refused one of the flags; or `to_list(unique=True)`
  drops a value that is equal to none it kept.
- **Tests**: `tests/ln/test_equality.py`, `tests/libs/hash/test_hash_obj.py`.

**Rejected**: keeping the tagged key and repairing its cache, which would keep 900 lines for telling `1` from `1.0`; and a hash made from the contents of
a dict, which changes when the dict does.
