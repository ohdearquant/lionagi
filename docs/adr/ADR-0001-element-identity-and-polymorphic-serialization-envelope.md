# ADR-0001: Element identity and polymorphic serialization envelope

- **Status**: Accepted
- **Kind**: Retrospective
- **Implementation-status**: implemented
- **Area**: core-data-model
- **Date**: 2026-07-09
- **Relations**: amended by [ADR-0166](ADR-0166-what-class-a-saved-element-may-become.md), which says what class a saved object may become, and by
  [ADR-0164](ADR-0164-a-flow-without-a-graph-class.md) D4, by which `Node` and the registry of classes left. The text of 2026 is
  [this file before 2027-01-01](https://github.com/ohdearquant/lionagi/blob/f26bf2fe3730ce93e1187a0bd536e43fe99a1bb0/docs/adr/ADR-0001-element-identity-and-polymorphic-serialization-envelope.md)

## Context

A message, a `Branch` and a `Session` are saved and loaded, and other objects refer to them. That raises two questions which a plain Pydantic model does not answer.

- **Which object is it?** A message keeps its place in a Branch while its content or its metadata changes, and after it was saved and loaded. Neither its values nor its place
  in memory can say that it is the same one.
- **Which class was it?** A Branch saves a list of messages of several classes. The reader has a dictionary and the class `Message`, and must make an `Instruction` of one and an
  `ActionResponse` of another.

`Element` (`lionagi/protocols/generic/element.py`) is the base class that answers both. Settings, a request and other values that are compared by what they hold are no `Element`s.

## Decision

### D1: an Element has an id, the time it was made, and metadata

```python
class Element(BaseModel):
    id: UUID  # a new uuid4, frozen
    created_at: float  # seconds since 1970, frozen
    metadata: dict

    @property
    def created_datetime(self) -> datetime: ...  # in UTC

    @classmethod
    def class_name(cls, full: bool = False) -> str: ...
```

- **Equality and hash go by the id alone**, whatever the classes and the other fields are. A copy made with `model_copy` has the id of the first, so the two are equal.
- An Element is true in a condition, also one that stands for an empty collection, unless its class says otherwise.
- `id` takes a UUID or its text. `created_at` takes a number, a `datetime`, or a text with an ISO date or a number. `None` is the present. An ISO text without a zone is in UTC. A
  `datetime` object without one is in the local zone, as Python reads it.
- `metadata` takes a mapping, or what has the form of one: an object with fields, such as a Pydantic model, or the JSON text of an object. `None` is an empty one. Any other value is
  an error. Before, a number or a text was dropped and the Element had empty metadata, and a list became a dictionary with its places as keys.
- A field the class does not have is an error. What a program wants to add to an object of lionagi's goes into `metadata`.
- These checks are made when the object is made. `metadata` can be set to another value later, and that one is not checked. A `created_at` that is not finite is refused when it is
  written as JSON.

- **Violated when**: two Elements with one id are not equal, the id of a loaded object is another than that of the saved one, or a value given as metadata is dropped without an error.
- **Tests**: `tests/protocols/generic/test_element.py`.

### D2: what is saved names its class, in the metadata

```python
{
    "id": "00000000-0000-0000-0000-000000000001",
    "created_at": 1.0,
    "metadata": {"source": "example", "lion_class": "lionagi.protocols.generic.element.Element"},
}
```

| call | gives |
|---|---|
| `to_dict()` | Python values, as `model_dump` gives them, with the id as text |
| `to_dict(mode="json")` | what a JSON reader gives back of `to_json()` |
| `to_dict(mode="db")` | the same, with `metadata` under the key `node_metadata`, or under `db_meta_key` |
| `to_json()` | the text, or with `decode=False` its bytes |

- `lion_class` is the full name of the class, with its module. Two programs can each have a class `Job`, and the short name would not tell them apart.
- It is written into the dictionary and not into the object. `from_dict` takes it out again. An object made by `model_validate`, or by its class, keeps it where the caller's metadata has
  it, and refuses it where it names another class.
- A field that holds `Undefined` or `Unset` is not written.
- The name sits in `metadata` and not in a field of its own, since 1.x saved it so, and what 1.x saved is read.
- Further arguments go to `model_dump`. Where `include` or `exclude` leaves the metadata out, the class is not named, and `from_dict` makes the class it is called on.
- `to_json` and both JSON forms refuse a number that is not finite. JSON has none, and `null` in its place could not be told from a real `null` by any reader.

`from_dict` and `from_json` read each of these forms, and change nothing in the dictionary they are given.

- `node_metadata` is read before `metadata`. Where data has both and neither is `None`, the second is not read.
- Data written with a `db_meta_key` of the program's own is read after the program has put that value back under `metadata`. Until then the key is an error, as any field the class does
  not have is.
- Saved metadata that is no mapping is an error.

- **Violated when**: an object of a class at the top of a module is saved in one of the four forms and comes back from `Element.from_dict` or `from_json` with another class, id, time or
  metadata, or with a field changed that JSON can hold.
- **Tests**: `tests/protocols/generic/test_element.py`, `tests/conversation/test_saved.py`.

### D3: the saved name is looked up, and a module is imported for it only when that is allowed

Importing a module runs its code. So a name that stands in data must not be enough to import one. `lionagi._class_registry.get_class` looks for the name in this order:

1. A dotted name in the module it gives, when that is imported already. The module's own names are read, and a `__getattr__` of the module is not called, since it can import others.
2. A dotted name under an allowed prefix: the module is imported. The prefixes are `lionagi.` and those a program added with `lionagi.ln.register_type_prefix("mypkg.")`.
3. A bare name, or one that begins with `lionagi.`, by its last part in a list of lionagi's own classes, which says where each is now. Early data has bare names such as `"Instruction"`, and
   1.x saved a Branch under a module that 2.0 does not have.

Any other name is a `ValueError`, which says how to allow a package.

- **The class found is taken only if it is the one `from_dict` was called on, or one under it** (ADR-0166 D2). `Element.from_dict` takes every `Element`.
- It is then made by its own `from_dict`, so a class that has one is loaded as it says.
- **What the prefix does not stop**: it says which modules are imported, and not which classes are used. Every class in a module that is imported already can be named. With the prefix
  `pkg.sub.` Python imports `pkg` too. What an allowed module imports itself is not looked at. Data that is not trusted is read with the class that the program wants, and not with `Element`.
- **What it costs**: a program that loads objects of a class of its own imports the class's module first, or allows its package. A class made inside a function is not found by its name,
  and its own `from_dict` still loads it.

- **Violated when**: a module outside the allowed prefixes is imported for a name in saved data.
- **Tests**: `tests/protocols/generic/test_element_lion_class_loading.py`.

D4, the `content` and the `embedding` of `Node`, left with the class. [ADR-0164](ADR-0164-a-flow-without-a-graph-class.md) D4 says what a program does in its place.

## Alternatives considered

- **No common base.** Each class would have the id, time and metadata it needs. The id and the way back from saved data would be written once more for messages, for a Branch and for a
  program's own classes.
- **Equality by value.** Two messages with the same text would be one, and a message whose metadata changed would no longer be found.
- **A field `type` beside the others.** It is easier to see. It is another shape than what 1.x saved.
- **Every class registered before it can be loaded.** No import would ever be made for a name. A program would have to write the list, for classes of lionagi's too, and a class in a
  module that is imported runs no code by being found.
- **Every Pydantic model an Element.** Settings and requests would get an id and a time, and two equal ones would no longer be equal.

## Amendment 3 (2027-01-01): what holds for 2.0

This comes from the maintainer's request of 2027-01-01 to remove the constraints this project had set for itself. What takes their place is the project's own choice. This text
replaces the record of 2026-07-09 and its two amendments.

- **Changed in D1**: metadata that is no mapping is an error. The record said so already, and the code dropped the value.
- **Changed in D2**: data that has `node_metadata` as `None` beside a filled `metadata` is read with the second. It was read with empty metadata.
- **Amendment 1 is D3**, without its two steps through the registry. Delta 1, a way for a program to have its own classes loaded, is answered by the prefixes and by ADR-0166.
- **Left with what they were about**: D4, delta 2 and the alternative on `Node.embedding`, with `Node`; the alternative of registering every subclass, with the registry; Amendment 2, the
  prefixes of packages that moved to `lionhub`, which is in the 1.x line alone.
- **Left without another place**: delta 3, how an `Edge` is read back, and the note on it. ADR-0004 cites them, and they are in the text of 2026.
