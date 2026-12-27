# ADR-0002: UUID-keyed ordered collection model

- **Status**: Accepted; D4 and D6 superseded 2026-10-16 by ADR-0129
- **Kind**: Retrospective
- **Area**: core-data-model
- **Date**: 2026-07-09
- **Relations**: extends ADR-0001

## Context

LionAGI collections need identity lookup, deterministic traversal, reusable orderings, and named
views without copying the underlying models. The shipped Pile, Progression, and Flow types answer
six related problems.

**P1 — Identity lookup and traversal order are different concerns.** A dictionary gives constant
time UUID lookup but not an independently editable order. A sequence gives order but makes identity
lookup linear and cannot by itself enforce that a UUID has a resident object.

**P2 — Construction and mutation must keep both representations aligned.** A collection becomes
invalid if its dictionary contains an item absent from the order, if the order names an absent
item, or if the default order contains duplicate UUIDs that address only one dictionary entry.

**P3 — Item admission had both nominal and structural definitions in the repository.** Pile used
a nominal `Observable` base and optional runtime classes, while the public contracts module
separately exported a runtime-checkable structural protocol requiring only an `id` property. The
D3 amendment of 2026-07-25 resolved this: there is one structural `Observable`, and Pile admission
uses it.

**P4 — A reusable ordering and a Pile-owned ordering do not share one multiplicity rule.** A
standalone Progression is a sequence and several mutators preserve repeated UUIDs. A Pile's default
Progression must be unique because it is the one-to-one traversal view of a UUID-keyed dictionary.

**P5 — Some consumers need several orderings over one stored set.** Session observation and
exchange-style mailboxes need the same item in several named sequences. Adding all named views to
every Pile would burden the common collection, while duplicating items would create divergent
copies.

**P6 — Sync and async callers need coordination, but the current surface evolved incrementally.**
Pile exposes a reentrant thread lock and a separate AnyIO lock. Decorated operations do not cover
every public read and mutation, and the two locks are not one unified snapshot mechanism.

The implementation anchors are `lionagi/protocols/generic/pile.py`,
`lionagi/protocols/generic/progression.py`, `lionagi/protocols/generic/flow.py`,
`lionagi/protocols/generic/element.py`, `lionagi/protocols/_concepts.py`, and
`lionagi/protocols/contracts.py`.

| Concern | Decision |
|---|---|
| Pile storage and order | D1: A Pile owns one UUID-to-item dictionary and one unique default Progression containing exactly the same UUIDs. |
| Addressing and mutation | D2: UUID/Element references address identity; integers and slices address positions; mutators update store and order together. |
| Item admission and wire shape | D3: Pile admission is structural (any object exposing an `id`, per the 2026-07-25 amendment) and optionally class-restricted; serialized collections are polymorphic item lists plus a serialized Progression. |
| Reusable ordering | D4: Progression stores an ordered UUID deque with set-backed membership, while duplicate behavior remains method-dependent. **Superseded 2026-10-16 by ADR-0129 D1**, which fixes multiplicity in the ordering type. |
| Named views | D5: Flow owns one item Pile and a Pile of named Progressions, validating that every view refers only to resident items. |
| Synchronization | D6: Pile and Flow provide method-level cooperative locks, not a general cross-context linearizability or snapshot contract. **Superseded 2026-10-16 by ADR-0129 D2**, which removes the collection locks in favour of the holder. |

This ADR deliberately does **not** decide:

- database indexes or persistence tables for collections; adapters consume the serialized model;
- durable queue or scheduler semantics; Progression is an ordering, not an acknowledgement queue;
- ~~the future choice between unique and repeated standalone sequences; the current mixed behavior
  is retrospective truth and remains a delta~~ — **decided in ADR-0129 D1**: multiplicity is a
  property of the ordering type, and delta row 3 below carries the code;
- ~~a unified sync/async concurrency design; the shipped locks and their limits are recorded, while
  the target requires a separate design decision~~ — **decided in ADR-0129 D2**: collections carry
  no locks, and coordination belongs to the holder; delta row 4 below carries the code.

## Decision

### D1 — Pile is one UUID-keyed store plus one unique default order

**The contract** (`lionagi/protocols/generic/pile.py`):

```python
class Pile(Element, Collective[T], Generic[T], Adaptable, AsyncAdaptable):
    collections: dict[UUID, T] = Field(default_factory=dict)
    item_type: set | None = Field(default=None, exclude=True)
    progression: Progression = Field(default_factory=Progression)
    strict_type: bool = Field(default=False, frozen=True)

    def __init__(
        self,
        collections: ID.ItemSeq = None,
        item_type: set[type[T]] = None,
        order: ID.RefSeq = None,
        strict_type: bool = False,
        **kwargs,
    ) -> None: ...
```

The invariant is:

```text
set(pile.collections.keys()) == set(pile.progression.order)
len(pile.collections) == len(pile.progression.order)
```

**Exact construction semantics**:

- Missing or falsey `collections` produces an empty dictionary, except that a falsey
  `Observable` such as an empty Pile or Progression is retained as one candidate item.
- A dictionary item is reconstructed with `Element.from_dict` before admission. Other input values
  pass through the `to_list_type` normalization helper.
- Items are keyed by `item.id`. Repeated input items with the same UUID overwrite the earlier
  dictionary value before the order is validated; the resulting store has one entry for that UUID.
- With no order, Pile creates a Progression in dictionary insertion order.
- A supplied order may be a serialized Progression dictionary, a Progression, or an accepted
  sequence of references. It must contain no duplicate UUIDs, have the same length as the store,
  and resolve every UUID to a dictionary key. Violations raise `ValueError` before construction.
- An empty supplied order is treated like no order and therefore becomes dictionary insertion
  order. An explicitly empty order cannot describe a non-empty unordered Pile.
- `strict_type` is frozen after construction. `collections` and `progression` remain mutable, so
  callers can bypass the invariant by mutating fields directly; supported mutation goes through the
  Pile methods.

The dictionary and Progression are both necessary: identity lookup does not have to follow display
order, and reordering does not rebuild or duplicate the objects.

### D2 — References address identity and integers/slices address order

Pile's public surface deliberately has two indexing domains.

**The contract** (`lionagi/protocols/generic/pile.py` and
`lionagi/protocols/generic/element.py`):

```python
ID.Ref = UUID | Element | str

def __getitem__(self, key: ID.Ref | ID.RefSeq | int | slice) -> Any | list | T: ...
def __setitem__(self, key, item) -> None: ...
def get(self, key, default=UNDEFINED, /) -> T | Pile | D: ...
def pop(self, key, default=UNDEFINED, /) -> T | Pile | D: ...
def include(self, item, /) -> None: ...
def exclude(self, item, /) -> None: ...
def update(self, other, /) -> None: ...
def insert(self, index: int, item, /) -> None: ...
def append(self, item, /) -> None: ...
```

**Exact read semantics**:

- A UUID selects `collections[uuid]`. An Element or reference sequence is normalized through
  `ID.get_id`; one match returns the item and multiple matches return a list.
- An integer first selects a UUID from the default Progression, then returns that item. A slice
  returns a scalar when exactly one item was selected and a list for multiple items; an empty or
  invalid slice raises `ItemNotFoundError`.
- Passing a Python type returns a new Pile filtered by that type. Passing another callable returns a
  new Pile of items for which the predicate is true.
- `get` and `pop` translate lookup/normalization failures to `ItemNotFoundError` unless a default was
  supplied, in which case the default is returned.
- `keys`, `values`, and `items` are materialized lists in Progression order. Despite the `keys`
  return annotation saying `Sequence[str]`, the actual members are UUID objects.
- Iteration snapshots the current Progression into a list, then performs live dictionary lookups.
  It stabilizes the order list only; removal after the snapshot can still make lookup fail.
- Pile truthiness is `not is_empty()`, overriding Element's always-true behavior.

**Exact mutation semantics**:

- `include` validates items, adds only missing UUIDs to the Progression, and updates dictionary
  values. Including an existing UUID therefore replaces the stored object without moving it.
- `update` replaces existing UUID values in place and delegates new UUIDs to `include`; `append` is
  an alias for that upsert behavior, not an always-add duplicate operation.
- `insert` rejects any item UUID already present, inserts new UUIDs at the requested Progression
  position, then updates the dictionary.
- Integer/slice assignment accepts only new item UUIDs, replaces the selected Progression segment,
  removes the displaced dictionary entries, and installs the new entries. Other assignment requires
  each supplied key to match one new item's UUID; it then appends those keys.
- `pop` by integer returns one item; a multi-item slice returns a new Pile. `pop` by several UUID
  references returns a list rather than a Pile. All popped UUIDs are removed from both structures.
- `exclude` silently ignores missing candidates and pops only present ones. `remove` raises
  `ItemNotFoundError` when the item is absent and rejects integer/slice arguments.
- Set-style `|`, `^`, and `&` operations accept only another Pile and derive membership from UUID
  identity while retaining the left Pile's type policy.
- A valid UUID string is declared as `ID.Ref`, and `validate_order` handles it for several reads and
  pops. The Pile-specific `to_list_type` helper instead returns a bare UUID for that string, not a
  one-item list; construction/order and non-positional assignment paths that use this helper are
  therefore inconsistent and are retained as delta 1.

### D3 — Pile admission is structural and its serialized constraint is not durable

> **Amendment (2026-07-25) — supersedes the 2026-07-20 note below**: Pile admission is
> **structural**. `Observable` is a single runtime-checkable `Protocol` in
> `lionagi/protocols/_concepts.py`: any object exposing an `id` satisfies
> `isinstance(item, Observable)` and is admissible. `Element` conforms through its `id` field
> without inheriting it (a Protocol cannot be a pydantic base). The two-symbol split stays
> gone — there is one `Observable`, and it is structural, so `isinstance` and Pile admission
> agree. Serializing a Pile remains the one Element-shaped boundary (dumping calls
> `to_dict()`).
>
> **How this decision got here.** Admission has now been decided three times and the arc
> matters, because the same ground has been re-argued twice without the reasons surviving in
> the record:
>
> 1. **Structural, first attempt.** `Observable` was a structural protocol and Pile admitted
>    anything with an `id`.
> 2. **The defect that ended it.** Admission and *id resolution* were structural at different
>    levels. Pile decided membership one way while `ID.get_id` and `validate_order` resolved
>    identity another, and `item_type` judged conformance at the class level, where a
>    data-member protocol cannot answer — `issubclass` is not supported for them by design. The
>    two halves disagreed, and the visible failure was an object that Pile *accepted* and then
>    could not address: it went in, and `pile[obj.id]` could not get it back out. A container
>    that admits what it cannot retrieve is worse than one that refuses the item outright.
> 3. **Nominal (2026-07-20).** The response was to make admission require inheritance. That
>    closed the disagreement by removing one side of it — nominal admission is checkable at the
>    class level, so the two halves could not diverge. It closed the defect at the cost of the
>    contract.
> 4. **Structural again, this amendment.** The disagreement is closed on its own terms instead.
>
> **Why the reason for step 3 no longer applies.** The revert happened because the class-level
> check and the instance-level check could disagree. They can no longer be asked to. `item_type`
> normalizes classes without judging conformance at all, because conformance is a property of
> instances and not of classes: a class that assigns `self.id` in `__init__` declares nothing at
> class level while every one of its instances conforms. The judgment therefore happens once, at
> admission, where the instance exists. Id resolution (`ID.get_id`, `validate_order`) resolves
> through the same structural check, so admission and retrieval are two uses of one rule rather
> than two rules that must be kept in agreement. This is the specific difference from the first
> attempt: not a better class-level check, but the removal of the class-level judgment that
> could disagree.
>
> **The checkable demonstration.** Naming a suite is a pointer, not a demonstration, so the
> guarantee is pinned to a named test:
> `tests/protocols/test_observable_protocol.py::TestPileAdmissionIsStructural.test_duck_typed_item_with_uuid_id_is_admitted`
> constructs an id-bearing object that inherits nothing, admits it to a Pile, and asserts it is
> a member, that `pile[duck.id]` returns *that same object*, that the Pile has length one, and
> that `exclude` removes it. Admitted, addressable, removable — the exact failure of step 2,
> reproduced and shown closed. Siblings cover admission at construction time and admission into
> a Progression.
>
> **Widening is not the safety argument.** Nominal-to-structural admits strictly more, so no
> existing inheritor is turned away. That is true and it is not why this is safe. Step 2 *was* a
> widening, and it broke: widening admission without widening resolution is what produced an
> accepted-but-unaddressable object. The safety comes from admission and resolution being
> widened together, which is what the named test checks. A future change that widens one without
> the other reproduces step 2, and the monotonicity argument would still appear to apply.
>
> The historical blocks below are retained as the record of states previously decided against.
>
> **Superseded — current-state note (2026-07-20)**: The code block and delta 2 below describe the state
> before issue #2017. `lionagi/protocols/contracts.py` (`ObservableProto`, the structural
> `Observable`/`LegacyObservable` aliases) is deleted; there is no exported structural
> convenience protocol anymore. The nominal ABC is the sole public Pile-item contract and
> keeps the name `Observable`: with the structural protocol deleted, the `Observable` name's
> `isinstance` meaning is unambiguously the nominal admission contract. Delta 2 is resolved; the block
> below is kept as the historical record of the state it decided against.

Pile imports `Observable` from `lionagi/protocols/_concepts.py`, an empty nominal ABC. This is
deliberately distinguished from the exported structural convenience protocol.

**The contracts**:

```python
# lionagi/protocols/_concepts.py
class Observable(ABC):
    """Observable entities must define 'id'."""

# lionagi/protocols/contracts.py
@runtime_checkable
class ObservableProto(Protocol):
    @property
    def id(self) -> object: ...

Observable = ObservableProto
LegacyObservable = protocols._concepts.Observable
```

```python
def _validate_item_type(value) -> set[type] | None: ...
def _validate_collections(
    value: Any,
    item_type: set | None,
    strict_type: bool,
) -> dict[UUID, T]: ...
```

**Exact semantics** (as decided at the time; the admission rule below was later
reverted — see the current-state note above for what the code does today):

- ~~With no `item_type`, every item must be an instance of the nominal ABC. Merely exposing an `id`
  property through the structural protocol is not sufficient.~~ Superseded: admission is
  structural again, and `item_type` no longer judges class-level conformance.
- `item_type` accepts classes and unions. A fully qualified class string is resolved when it reaches
  validation as a member of a list, tuple, or set. A single string counts as a list holding it;
  `to_list_type` used to discard it before the resolver saw it. ~~Every resolved member must be a
  nominal Observable subclass~~ — superseded: a resolved member need only be a class, since
  conformance is a property of instances and is established at admission. Duplicated declarations
  raise LionAGI `ValidationError`.
- With `strict_type=False`, an item's concrete type may be any subclass of an allowed class. With
  `strict_type=True`, `type(item)` must be exactly one allowed class.
- Invalid item types and invalid items fail before the Pile dictionary/order is committed.
- `collections` serializes as a list of each item's polymorphic `to_dict()` output. `progression`
  serializes as its full Element dictionary. `strict_type` is serialized.
- `item_type` is declared with `exclude=True`; despite a field serializer existing for it, the
  normal Pile dictionary does not carry the allowed-class set. `Pile.from_dict` calls the
  constructor with the fields present, so a standalone round trip loses the runtime admission
  constraint while retaining `strict_type`.

The nominal check is the implemented behavior because Pile needs model identity and serialization,
not merely a property named `id`. The mismatch with the public structural alias is still a source
of extension ambiguity and remains delta 2.

### D4 — Progression is an ordered UUID sequence with method-dependent multiplicity

**The contract** (`lionagi/protocols/generic/progression.py`):

```python
class Progression(Element, Ordering[T], Generic[T]):
    order: deque[UUID] = Field(default_factory=deque)
    name: str | None = None
    _members: set[UUID] = PrivateAttr(default_factory=set)
```

Input is flattened by `validate_order`: Elements contribute their IDs; mappings contribute keys;
UUIDs and UUID strings become UUIDs; nested list, tuple, and set containers are flattened; `None`
is ignored; any other member raises `ValueError`.

**Exact semantics**:

- `_members` is rebuilt as `set(order)` after validation. It accelerates membership but does not
  encode occurrence count.
- `include` is set-like: it appends only UUIDs absent from `_members`, returns whether anything was
  added, returns `True` for empty input, and returns `False` for invalid input.
- `append`, `extend`, `insert`, `+=`, construction, and slice/integer assignment do not reject a UUID
  already in the deque. Repetitions remain visible to iteration, length, `count`, serialization, and
  positional access.
- Membership asks whether every normalized reference occurs at least once. An empty normalized input
  therefore returns `True` by Python's `all([])` behavior; invalid input returns `False`.
- `exclude`, `remove`, and subtraction remove every occurrence of each selected UUID. For empty
  normalized input, `exclude` returns true as a successful no-op; otherwise it returns whether
  length decreased. `remove` also returns normally for empty input and raises if any non-empty
  requested UUID is absent.
- `pop`/`popleft` remove one occurrence and remove the UUID from `_members` only after its last
  occurrence leaves the deque.
- Integer lookup returns a UUID. Slice lookup returns a new Progression and rejects an empty slice.
  Out-of-range lookup raises `ItemNotFoundError`.
- Integer assignment uses only the first normalized UUID, silently ignoring additional UUIDs;
  empty input raises `IndexError`. An integer beyond the deque inserts that first UUID according to
  `deque.insert`; slice assignment consumes every normalized UUID and rebuilds the deque. `move`,
  `swap`, and `reverse` preserve membership and multiplicity.
- Progression equality compares ordered UUID contents and `name`, not inherited Element UUID. This
  intentionally differs from Element equality.

Pile construction imposes uniqueness on its default Progression; standalone and Flow-owned
Progressions do not. No caller can safely infer a universal duplicate rule from the type alone.

> **Superseded (2026-10-16) by ADR-0129 D1.** This heading's "method-dependent multiplicity", the
> sentence above, and the Context table's "Reusable ordering" row ("duplicate behavior remains
> method-dependent") describe the shipped state and are superseded. The rule now decided is that
> multiplicity is a property of the ordering type: a unique order belongs to a collection and
> admits no second position for a resident id, while a repeated order is a standalone sequence.
> See ADR-0129 for the decision, the code that does not follow it yet, and the rejected
> alternatives.

### D5 — Flow owns multiple referentially valid views over one item Pile

**The contract** (`lionagi/protocols/generic/flow.py`):

```python
class Flow(Element, Generic[E, P]):
    name: str | None = None
    items: Pile[E] = Field(default_factory=Pile)
    progressions: Pile[P] = Field(default_factory=Pile)
    _progression_names: dict[str, UUID] = PrivateAttr(default_factory=dict)
    _lock: threading.RLock = PrivateAttr(default_factory=threading.RLock)

    def add_progression(self, progression: P) -> None: ...
    def remove_progression(self, key: UUID | str | P) -> None: ...
    def get_progression(self, key: UUID | str | P) -> P: ...
    def add_item(self, item: E, progressions=...) -> None: ...
    def remove_item(self, item_id: UUID | str | Element) -> None: ...
```

**Exact semantics**:

- Construction and `from_dict` compute `item_ids = set(items.keys())` and reject any Progression
  containing a UUID outside that set. An empty Flow is valid.
- `_progression_names` indexes only truthy names. During normal `add_progression`, a duplicate name
  raises `ItemExistsError`; UUID identity remains enforced by the Progressions Pile. Construction
  does not separately reject duplicate names, so rebuilding the private index leaves the last
  Progression with a repeated name addressable by that name.
- `add_progression` validates all references before modifying the Pile. Unnamed Progressions are
  valid and can be addressed only by UUID or instance.
- Name lookup wins for a string key. If no name matches, Flow tries to parse the string as a UUID.
  A missing non-UUID name is translated to `ItemNotFoundError`.
- `add_item` resolves UUID and name references against the Flow before inserting the item. A
  Progression instance is accepted directly without checking that it is resident in
  `flow.progressions`; the method can therefore upsert the item into the Flow and append its UUID to
  an external Progression that the Flow does not own. For every resolved or directly accepted view,
  repeated calls can append the same UUID repeatedly.
- `remove_item` removes every occurrence of the UUID from every Progression, then removes the item
  from the item Pile. `clear` clears both Piles and the private name index.
- Python-mode serialization explicitly calls nested `Pile.to_dict()` so concrete item classes are
  preserved. `from_dict` accepts a Pile, serialized dictionary, or item list for each Pile, manually
  validates referential integrity, uses `model_construct`, then rebuilds private fields.
- The same stored item may appear in several Progressions without copying the item object.

Flow, rather than Pile, owns the cost of multiple views because only the consumers that need named
orders should carry their lifecycle and referential-integrity rules.

### D6 — Synchronization is method-level and cooperative

Pile owns two independent private locks:

```python
_lock: threading.RLock
_async_lock: lionagi.ln.concurrency.Lock  # wraps anyio.Lock
```

`synchronized` (in `lionagi/ln/_utils.py`) takes the RLock alone. `async_synchronized` takes the
AnyIO lock and then acquires the RLock with a non-blocking spin (a short sleep between attempts), so
it never blocks the event loop while a sync thread holds `_lock`; because it holds both, an async
method and a `synchronized` method on the same `Pile` exclude each other, in one thread and across
threads. `_both_locks` (`lionagi/protocols/generic/pile.py::Pile._both_locks`) applies the same ordered pair to an unscoped region.

**Exact semantics**:

- Sync `__setitem__`, `pop`, `include`, `exclude`, `clear`, `update`, `insert`, `append`, `get`,
  `keys`, `values`, `items`, `is_empty`, `size`, `__getitem__`, `__contains__`, `__len__`, `__bool__`,
  and `filter` acquire the RLock through `synchronized`; each acquires it for the duration of that
  one call. `__iter__` takes the RLock directly to snapshot the order. `remove` and the set-style
  operators (`__ior__`, `__or__`, `__ixor__`, `__xor__`, `__iand__`, `__and__`) call decorated
  methods but are not themselves one critical section, and direct public-field mutation is
  unprotected.
- Async mutation/read wrappers acquire the AnyIO lock and then the RLock, in that order. Undecorated
  helpers such as `_setitem`, `_get`, `_pop`, and `_insert` are not lock sites on their own and
  inherit whatever their caller holds.
- The two locks do exclude each other by design, so a sync caller and an async caller never overlap
  in a decorated method. The spin loop is the mechanism, and it is bounded by the sync critical
  section it waits on. A caller that takes the `async_lock` property alone gets task-level
  serialization only, not the cross-thread boundary `async_synchronized` and `_both_locks` provide.
- Sync iteration snapshots only Progression order. Async iteration snapshots order under
  `_both_locks`, releases them, and then performs live dictionary lookups.
- Pickle restoration and deep copy create fresh lock instances; locks are not serialized or shared
  with the copy.
- `adump` snapshots dictionary UUIDs and a DataFrame under `_both_locks`, writes outside the locks,
  and, when `clear=True`, later removes only the snapshotted UUIDs under a second `_both_locks`
  region (`lionagi/protocols/generic/pile.py::Pile.adump`). Items added during the write are retained.
- Synchronous `dump(clear=True)` is format-dependent in the shipped control flow: Parquet reaches
  the final `clear()` call, while JSON-lines and CSV return immediately after their writer and do
  not clear. Async `adump(clear=True)` applies the snapshot removal after all three supported
  writers.
- Flow uses a separate RLock around its own named-view and item-management methods. External
  mutation of its public Piles or Progressions bypasses that lock and can violate referential or
  name-index invariants.

These facilities support disciplined cooperative use and individually serialized common mutations.
They do not promise a linearizable mixed thread/async collection, immutable snapshots, or atomic
multi-method transactions.

> **Superseded (2026-10-16) by ADR-0129 D2.** The locks above and the Context table's
> "Synchronization" row ("method-level cooperative locks") are the shipped state. The rule now
> decided is that a collection type owns no lock: one holder at a time, a snapshot where several
> reads must agree, and coordination at the holder rather than inside the type. ADR-0129 lists the
> holders, the two sites that await while holding a collection lock, and the accepted records whose
> presumptions change. See ADR-0129 for the decision and the rejected alternatives.

## Consequences

Identity lookup remains independent from traversal order, and one stored object can participate in
several named sequences without duplication. Pile construction rejects the most damaging split-
brain states between dictionary and default order. Flow centralizes the additional cost and
integrity rules of multiple views.

The design also carries concrete maintenance costs:

- contributors must choose the correct identity or positional access domain and account for scalar
  versus list/Pile return shapes;
- Progression multiplicity depends on the mutator and owner;
- ~~Pile's nominal admission rule differs from the exported structural protocol and is not fully
  preserved in its wire payload;~~ superseded by the D3 amendment of 2026-07-25, which leaves one
  structural `Observable`; the class restriction is still not preserved in the wire payload;
- valid UUID strings do not normalize consistently on every Pile path;
- Flow can mutate a Progression instance that is not one of its owned named views;
- synchronous dump-and-clear behavior differs by selected file format; and
- callers currently need to know which lock and mutation discipline protects a compound operation.

Reversing D1 or D2 affects nearly every collection consumer. Replacing D4's multiplicity behavior
requires a data and caller audit because serialized repeated sequences already exist. Replacing D6
is mechanically local to collection methods but semantically broad: it changes blocking,
reentrancy, async scheduling, and snapshot guarantees.

## Current-vs-ideal delta

The two questions D4 and D6 left open are decided in **ADR-0129**; rows 3 and 4 below carry the
code work.

| # | Delta | Size | Issue |
|---|---|---|---|
| 1 | Fix Pile UUID-string reference normalization in `to_list_type`; acceptance requires valid UUID strings to work as one-item references on the paths that fail today — `__getitem__`, `__setitem__`, `exclude`, and `order=` at construction — with regression coverage (`get` and `pop` already route through `validate_order` and work). | S | #2012 |
| 2 | ~~Define one public Pile-item contract and align the exported Observable protocol with it~~ — **Resolved 2026-07-20**: the structural protocol is deleted, the nominal ABC is the sole contract, exported as `Observable`, enforced by item-type validation, with extension tests in `tests/protocols/test_observable_protocol.py`. **Superseded 2026-07-25 by the D3 amendment**: the one `Observable` is structural, and Pile admits any object exposing an `id`. | M | #2017 |
| 3 | ~~Decide and enforce Progression multiplicity semantics for standalone Progressions, Pile default order, and Flow named views; acceptance requires append, extend, insert, serialization, and membership behavior to match the documented rule~~ — **Narrowed 2026-10-16; the rule is decided in ADR-0129 D1**: split the one ordering type into a unique order and a repeated order, with Pile's default order, standalone sequences, and serialization following the rule their type names. Acceptance requires the unique order to reject a resident id from construction and from `append`, `extend`, `insert`, `+=`, and positional assignment with the error the Pile raises today (construction is named because `Progression(order=[uid, uid])` keeps the duplicate today, `lionagi/protocols/generic/progression.py::Progression._validate_ordering`), while the repeated order stores a second position for each; `include` to stay set-like and `exclude` to remove every occurrence on both; `Pile(order=<order instance>)` to build its own order, so a test that appends to the caller's instance observes `pile.progression` unchanged; and an ordering and Pile/Flow round trip to reconstruct each type with its own multiplicity intact. | M | (filled at issue-open time) |
| 4 | ~~Publish and enforce Pile synchronization and snapshot semantics; acceptance requires every public mutator and read API to be audited against a stated sync, async, and mixed-context contract, with stable snapshot APIs where live traversal is unsafe~~ — **Narrowed 2026-10-16; the design is decided in ADR-0129 D2**: remove the Pile and Flow locks, add the snapshot value, and move each affected holder onto the holder rule. Acceptance requires `Pile` to expose no lock (no `lock` or `async_lock` attribute and no lock private field), and `Pile.snapshot()` to return a tuple of ids equal to the order at call time and unchanged by later mutation; each named holder — `Session` over `branches`, `MessageManager` over `messages`, `Exchange` over `flows`, `DataLogger` over `logs`, `Executor` over its event pile, `InMemoryStore` over its item `Pile`, and `Flow` over its named views — to pass a test that exercises its concurrent path without a collection lock, including the two sites that await while holding one today (`Session.asplit`, `Pile.adapt_to_async`). | M | (filled at issue-open time) |
| 5 | Define and enforce Progression ownership in `Flow.add_item`; acceptance requires instance, UUID, and name references to follow one documented residency rule, reject invalid ownership before item insertion, and never mutate an external view accidentally. | S | (filled at issue-open time) |
| 6 | Make `Pile.dump(clear=True)` consistent across JSON-lines, CSV, and Parquet; acceptance requires every format either to clear the same documented pre-write snapshot after success or to retain it, with failure-path tests. | S | (filled at issue-open time) |

## Alternatives considered

### Dictionary insertion order as the only order

Python dictionaries preserve insertion order, so Pile could omit Progression. That would make
initial traversal deterministic, but arbitrary reordering, positional replacement, and multiple
views would require rebuilding dictionaries or copying items. An explicit UUID sequence keeps
storage identity independent from current processing order.

### A list of items with linear identity lookup

A list would unify storage and order and remove the split-representation invariant. UUID lookup,
membership, replacement, and graph endpoint resolution would become linear scans, and duplicate
identity behavior would remain ambiguous. The dictionary plus Progression pays one extra structure
for direct lookup and explicit order.

### Several Progressions inside every Pile

This would make named views directly available on the common collection. Most Piles need only one
order, and every Pile would then need naming, referential integrity, and view-removal rules. Flow
keeps that complexity in the consumers that need it.

### Copy each item into every named sequence

Independent lists would avoid reference validation, but a content change in one list would not
update the others and UUID identity would no longer select one authoritative object. Flow stores
objects once and sequences only UUIDs.

### Structural `id`-only admission

Accepting `ObservableProto` would make lightweight third-party objects easy to store. Pile also
serializes every item with `to_dict` and reconstructs dictionaries through Element, so an `id`
property alone is not the full operational contract. ~~The current code retains nominal admission;
delta 2 requires choosing and documenting the complete extension surface rather than pretending the
structural alias is sufficient.~~ Superseded: the D3 amendment of 2026-07-25 adopted structural
admission, and serializing a Pile remains the one Element-shaped boundary.

### Unique Progressions everywhere

A universal set-like order would simplify membership and align standalone Progression with Pile.
It would remove the ability to represent repeated sequence visits and would change `append`,
`extend`, `insert`, and already serialized data. ADR-0129 D1 rejects it: the repeated order is kept
for the standalone sequences that carry a second visit, and ADR-0002 delta row 3 tracks the split.

### Duplicate-preserving Pile default order

Allowing repeated UUIDs in Pile's default Progression would represent the same dictionary item at
several positions, but Pile length, pop, replacement, and dictionary/order equality would become
occurrence-sensitive. Construction deliberately rejects this even though standalone Progression can
represent it.

### One cross-context lock for all operations

A unified lock and snapshot API could provide a stronger contract to mixed sync/async callers. A
threading lock cannot be awaited safely as the only async primitive, while an AnyIO lock is not a
drop-in synchronous lock; changing all methods also risks deadlock and event-loop blocking. ADR-0129
D2 removes the locks rather than unifying them, and ADR-0002 delta row 4 tracks the code.

### Require every Progression instance passed to Flow to be resident

`add_item` could resolve a Progression instance through its UUID exactly as it resolves UUID and
name inputs. That would make the Flow the sole owner of every mutated view and reject an external
Progression before inserting the item. The shipped method treats an instance as already resolved,
which avoids one lookup but bypasses the Flow's residency boundary. No stronger rationale for that
shortcut is recorded; delta 5 retains the ownership correction.

### One dump-and-clear path for every file format

All synchronous writers could fall through to one post-write `clear()` block, matching async
`adump`. That would make `clear=True` independent of the selected format. JSON-lines and CSV
currently return their adapter result from inside the format branch, so only Parquet reaches the
shared clear block. No format-specific retention rationale is recorded; delta 6 treats the split as
a control-flow defect rather than a deliberate storage policy.

## Notes

`Pile.dump` and `adump` support JSON-lines, CSV, and Parquet through DataFrame adapters. Those file
formats are transport conveniences, not a second collection identity model. Parquet requires
`pyarrow`; DataFrame conversion requires pandas and raises an installation-oriented `ImportError`
when unavailable. From 2.0 a Pile builds the DataFrame itself and has no adapters and no `adapt_*`
method ([ADR-0159](ADR-0159-the-operations-and-a-flow-over-the-runtime.md) Amendment 12).
