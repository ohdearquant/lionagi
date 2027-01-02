"""A Spec is one thing an actor lets be said outward (ADR-0148/C1).

A Spec is a Pydantic model class registered under a name. The class is the guidance the model
reads and the validator the system runs; there is no second schema.
"""

from __future__ import annotations

import enum
import itertools
import json
import keyword
import re
import types
import typing
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Iterator

from pydantic import AliasChoices, BaseModel, PydanticUserError, RootModel, TypeAdapter
from pydantic.fields import FieldInfo

from lionagi.ln.fuzzy import string_similarity

__all__ = (
    "Spec",
    "spec_name",
    "field_key",
    "field_keys",
    "words",
    "misspelled",
    "read_keys",
    "none_read",
    "unread",
    "render_guidance",
    "Operable",
)

Spec = type[BaseModel]

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
# a key the actor's two readers both take bare: an OUT{} tag quotes a bare `[A-Za-z_]\w*` key (lndl's
# `_BARE_KEY`), and a program reads a Python name, NFKC-normalized, never a keyword or a `__` name
_BARE = re.compile(r"[A-Za-z_]\w*")
_BETWEEN = re.compile(r"[\s_-]+")  # what separates the words of a key
_ALIKE = 0.85  # from here on a key may be a field's name misspelled, or say the opposite of it


def spec_name(spec: Spec) -> str:
    """The name a Spec is said under: `__spec_name__` when the class sets it, else its snake_case name."""
    explicit = getattr(spec, "__spec_name__", None)
    if isinstance(explicit, str) and explicit:
        return explicit
    return _CAMEL.sub("_", spec.__name__).lower()


def field_key(spec: Spec, name: str) -> list[str | int]:
    """Where validation reads field `name`, key by key, one key when one will do: its alias unless the
    spec reads names only, the first alternative that is one key, the name when the alias is a path
    and the spec reads names too; else the alias path whole, which only a nested value fills.

    The keys are chosen together for each group of fields whose paths overlap, so that a value written
    at each field's key is read back as that field (`_reads_back`); a field's key bears on no field
    outside its group. A field is offered its one key first unless another field is read from in or
    around it, then its paths in the order validation tries them; earlier fields are served first.
    When no choice among a group's first 1024 reads every field of it back, each field of the group is
    named by the first path validation tries. Each call chooses every field's key: to name several
    fields, take `field_keys` once."""
    return field_keys(spec)[name]


def field_keys(spec: Spec) -> dict[str, list[str | int]]:
    """Every field's `field_key`, chosen together, by field name. Read from the spec as it stands, so
    a changed config or a rebuilt class is followed."""
    paths = {name: _paths(spec, name) for name in spec.model_fields}
    around = _index(paths)
    offered = {}
    for name, own in paths.items():
        key = _one_key(spec, name)
        shared = bool(around(key) - {name})
        offered[name] = own if shared else [key, *(p for p in own if p != key)]
    keys: dict[str, list[str | int]] = {}
    for group in _groups(paths, around):
        # in order of preference; past the first 1024 the group keeps its first paths
        for choice in itertools.islice(itertools.product(*(offered[n] for n in group)), 1024):
            chosen = dict(zip(group, choice, strict=True))
            if _reads_back(chosen, paths):
                break
        else:
            chosen = {name: paths[name][0] for name in group}
        keys.update(chosen)
    return {name: keys[name] for name in paths}


def words(key: str) -> str:
    """`key` without case and separators. A key a model wrote is a field's when the two are the same in this."""
    # A letter at a time: `lower` of a whole word has two forms of `Σ`, and `casefold` reads `ß` as `ss`
    return "".join(map(_small, _BETWEEN.sub("", key))) or key


def _small(letter: str) -> str:
    # by way of its capital, which `ı` shares with `i`
    return folded if len(folded := letter.upper().casefold()) == 1 else letter.lower()


def misspelled(written: Iterable[object], fields: Iterable[str]) -> str | None:
    """What is wrong with a written key that is no field's and very like one that was left out, with two that are both
    the same field's, or with one that may be either of two fields'. A value would be lost without a word."""
    fields = list(fields)
    names = {words(name): name for name in fields}
    written = [key for key in written if isinstance(key, str)]
    if why := _of_two(written, fields):
        return why
    exact = {words(key) for key in written if key in names.values()}
    said: dict[str, str] = {}
    for key in written:
        word = words(key)
        if word in said and word in names and word not in exact:
            return f"{said[word]!r} and {key!r} are both {names[word]!r}. Write it once, as {names[word]!r}"
        said[word] = key
    if left_out := [word for word in names if word not in said]:
        for word in (word for word in said if word not in names):
            if alike := string_similarity(
                word, left_out, threshold=_ALIKE, return_most_similar=True
            ):
                key, name = said[word], names[alike]
                return (
                    f"{key!r} is the name of no field, and there is no {name!r}. Write {name!r} if that is what it"
                    f" is, and leave {key!r} out if it is not"
                )
    return None


def _of_two(written: Iterable[object], fields: Iterable[str]) -> str | None:
    """What is wrong with a written key that differs from several fields in case and separators only, when one of
    these is left out."""
    alike: dict[str, set[str]] = {}
    for name in fields:
        alike.setdefault(words(name), set()).add(name)
    written = [key for key in written if isinstance(key, str)]
    for key in written:
        either = alike.get(words(key), set())
        if len(either) > 1 and key not in either and not either <= set(written):
            return f"{key!r} may be {' or '.join(sorted(map(repr, either)))}. Write the one it is"
    return None


def read_keys(spec: Spec, written: Iterable[object]) -> dict[object, object]:
    """For each key a model wrote, the one `spec` reads: another writing of a field's key is that key, and any other
    stays as it is, and so do two that are the same field's. A `ValueError` says which one is `misspelled`, or may be
    either of two fields', or that none is a field's: an object of defaults is not what the model said."""
    keys = list(written)
    if issubclass(spec, RootModel):  # the keys are the value
        return {key: key for key in keys}
    paths = {name: _paths(spec, name) for name in spec.model_fields}
    read = {path[0] for own in paths.values() for path in own}
    alike: dict[str, set[object]] = {}
    for key in read:
        alike.setdefault(words(str(key)), set()).add(key)
    found = {}
    for key in keys:
        same = alike.get(words(key), set()) if isinstance(key, str) and key not in read else set()
        found[key] = next(iter(same)) if len(same) == 1 and not same & set(keys) else key
    twice = {key for key, n in Counter(found.values()).items() if n > 1}
    found = {key: key if name in twice else name for key, name in found.items()}
    if spec.model_config.get("extra") != "allow":
        said = set(found.values())
        one = {name: key[0] for name, key in field_keys(spec).items()}
        left_out = [
            str(key) for name, key in one.items() if said.isdisjoint(p[0] for p in paths[name])
        ]
        strays = [key for key in found.values() if key not in read]
        if why := _of_two(found, map(str, read)) or misspelled(strays, left_out):
            raise ValueError(why)
        if one and found and len(stray := unread(spec, found.values())) == len(found):
            raise ValueError(none_read(stray, one.values()))
    return found


def none_read(written: Iterable[object], fields: Iterable[object]) -> str:
    """What is wrong with an object that has none of the `fields`."""
    named, known = (", ".join(map(repr, keys)) for keys in (written, fields))
    return f"{named} is the name of no field. The fields are {known}"


def unread(spec: Spec, written: Iterable[str]) -> list[str]:
    """The keys that no field of `spec` reads, which pydantic leaves out without a word. None are where the spec says
    itself what becomes of them, by its `extra` or a validator that is given them before the fields are read."""
    if spec.model_config.get("extra") is not None or issubclass(spec, RootModel):
        return []
    own = spec.__pydantic_decorators__.model_validators.values()
    if any(one.info.mode != "after" for one in own):
        return []
    read = {path[0] for name in spec.model_fields for path in _paths(spec, name)}
    return [key for key in written if key not in read]


def _index(paths: dict[str, list[list[str | int]]]) -> Callable[[list[str | int]], set[str]]:
    """Who reads in or around a path: the fields with a path that is it, leads into it, or lies inside
    it (`_overlap`), found by the path's own prefixes rather than by every other path."""
    exact: dict[tuple[str | int, ...], set[str]] = {}
    under: dict[tuple[str | int, ...], set[str]] = {}
    for name, own in paths.items():
        for path in own:
            key = tuple(path)
            exact.setdefault(key, set()).add(name)
            for i in range(1, len(key) + 1):
                under.setdefault(key[:i], set()).add(name)

    def around(path: list[str | int]) -> set[str]:
        key = tuple(path)
        found = set(under.get(key, ()))
        for i in range(1, len(key)):
            found |= exact.get(key[:i], set())
        return found

    return around


def _groups(
    paths: dict[str, list[list[str | int]]], around: Callable[[list[str | int]], set[str]]
) -> list[list[str]]:
    """The fields joined wherever a path of one overlaps a path of another, each group in declaration
    order."""
    root = {name: name for name in paths}

    def find(name: str) -> str:
        while root[name] != name:
            root[name] = root[root[name]]
            name = root[name]
        return name

    for name, own in paths.items():
        for path in own:
            for other in around(path):
                root[find(other)] = find(name)
    groups: dict[str, list[str]] = {}
    for name in paths:
        groups.setdefault(find(name), []).append(name)
    return list(groups.values())


def _reads_back(keys: dict[str, list[str | int]], paths: dict[str, list[list[str | int]]]) -> bool:
    """Whether every field is read back from its key when each is written there and nothing else is: no
    key is another's or lies inside it, and each path validation tries before a field's key is then
    missing (it touches no key) or lies inside another field's value, which holds there what it held
    when that value was read, with no missing path tried before it."""
    around = _index({name: [key] for name, key in keys.items()})
    for name, key in keys.items():
        if around(key) - {name}:
            return False
        missing = False
        for path in paths[name][: paths[name].index(key)]:
            hit = around(path) - {name}
            if (
                _overlap(path, key)
                or any(len(path) <= len(keys[k]) for k in hit)
                or (hit and missing)
            ):
                return False
            missing = missing or not hit
    return True


def _one_key(spec: Spec, name: str) -> list[str | int]:
    alias = spec.model_fields[name].validation_alias
    if not spec.model_config.get("validate_by_alias", True):
        return [name]
    if isinstance(alias, AliasChoices):  # validation reads any one of them
        alias = next((c for c in alias.choices if isinstance(c, str)), alias.choices[0])
    if alias is None:
        return [name]
    if isinstance(alias, str):
        return [alias]
    if _by_name(spec):
        return [name]
    return list(alias.path)


def _paths(spec: Spec, name: str) -> list[list[str | int]]:
    """Every path validation reads field `name` from, in the order it tries them: the alias, or each of
    its alternatives, then the name when the spec reads names too."""
    alias = spec.model_fields[name].validation_alias
    if alias is None or not spec.model_config.get("validate_by_alias", True):
        return [[name]]
    choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
    paths = [[c] if isinstance(c, str) else list(c.path) for c in choices]
    return paths + [[name]] if _by_name(spec) else paths


def _by_name(spec: Spec) -> bool:
    # populate_by_name sets validate_by_name when the config leaves it unset
    return bool(spec.model_config.get("validate_by_name"))


def _overlap(a: list[str | int], b: list[str | int]) -> bool:
    """Whether one path is the other or leads into it."""
    return a[: len(b)] == b or b[: len(a)] == a


def _said(key: str) -> str:
    """A path's first key as the guidance says it: bare when an OUT{} tag and a program both read it back
    as itself, else quoted as the keys after it are."""
    bare = (
        _BARE.fullmatch(key) is not None
        and key.isidentifier()
        and not keyword.iskeyword(key)
        and not key.startswith("__")
        and unicodedata.normalize("NFKC", key) == key
    )
    return key if bare else _quoted(key)


def _quoted(key: str | int) -> str:
    """A path key as a literal both readers take: a list index as its number; a string in double quotes,
    its printable characters as they are and the rest escaped as Python reads an escape."""
    if not isinstance(key, str):
        return json.dumps(key)
    out = []
    for c in key:
        if c in '"\\':
            out.append("\\" + c)
        elif c.isprintable():
            out.append(c)
        elif (
            ord(c) > 0xFFFF
        ):  # JSON would write a surrogate pair, which Python reads as two characters
            out.append(f"\\U{ord(c):08x}")
        else:
            out.append(json.dumps(c)[1:-1])
    return '"' + "".join(out) + '"'


def _render_type(annotation: object) -> str:
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if annotation is Ellipsis:
        return "..."
    if (
        origin is typing.Annotated
    ):  # an item inside a type: what holds for it is said beside its type
        fields = [mark for mark in args[1:] if isinstance(mark, FieldInfo)]
        described = next((f.description for f in fields if f.description), None)
        said = _remarks(described, [*args[1:], *(mark for f in fields for mark in f.metadata)])
        return f"{_render_type(args[0])} ({said})" if said else _render_type(args[0])
    if origin is None:
        if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
            return " | ".join(repr(member.value) for member in annotation)
        # a class, a type variable, a NewType: by its name, never its repr (`~T`, `module.UserId`)
        return getattr(annotation, "__name__", None) or str(annotation)
    if origin is typing.Union or origin is types.UnionType:
        return " | ".join(_render_type(a) for a in args)
    if origin is typing.Literal:
        return " | ".join(repr(a) for a in args)
    name = getattr(origin, "__name__", str(origin))
    if args:
        return f"{name}[{', '.join(_render_type(a) for a in args)}]"
    return name


# what a field's constraints are called on the metadata pydantic keeps, and how the model is told of each
_BOUNDS = (
    ("ge", ">= {}"),
    ("gt", "> {}"),
    ("le", "<= {}"),
    ("lt", "< {}"),
    ("multiple_of", "a multiple of {}"),
    ("min_length", "at least {} long"),
    ("max_length", "at most {} long"),
    ("pattern", "matches {}"),
)


def _remarks(description: str | None, metadata: Iterable[object]) -> str:
    """What is said of a value beside its type: its description, then its bounds."""
    said = [description] if description else []
    said += [
        text.format(bound)
        for held in metadata
        for key, text in _BOUNDS
        if (bound := getattr(held, key, None)) is not None
    ]
    return "; ".join(said)


def _is_model(annotation: object) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _named(annotation: object) -> Iterator[object]:
    """What an annotation holds that its name alone does not explain, in the order it names them: a
    model, a dataclass, a TypedDict, a named tuple, an alias of another type."""
    marks = ("__dataclass_fields__", "__required_keys__", "_fields", "__value__")
    bare = typing.get_origin(annotation) or annotation  # `Pair[int]` lacks the marks of `Pair`
    if _is_model(annotation) or any(hasattr(bare, mark) for mark in marks):
        yield annotation
    args = typing.get_args(annotation)
    for arg in args[:1] if typing.get_origin(annotation) is typing.Annotated else args:
        yield from _named(arg)


def _first_line(spec: object) -> str:
    return next(iter((spec.__doc__ or "").strip().splitlines()), "").strip()


def render_guidance(spec: Spec) -> str:
    """What the model is told about one Spec: its name, its docstring's first line, its fields, and once
    each what they hold that a name alone does not explain, a model by its fields."""
    doc = _first_line(spec)
    lines = [f"{spec_name(spec)}{f': {doc}' if doc else ''}", *_render_fields(spec, "  ")]
    held = [n for f in spec.model_fields.values() for n in _named(f.annotation)]
    told: set[int] = set()
    for named in held:  # it grows as models are told, by what they hold in turn
        if id(named) in told:
            continue
        told.add(id(named))
        name = _render_type(named)
        if not _is_model(named):
            try:
                schema = TypeAdapter(named).json_schema()
            except PydanticUserError:  # it has no JSON schema: its name is all there is to say
                continue
            lines.append(f"  {name} is what this JSON schema says: {json.dumps(schema)}")
            continue
        if issubclass(named, RootModel):  # read as the value itself, never as an object with `root`
            root = named.model_fields["root"]
            beside = _first_line(named), _remarks(root.description, root.metadata)
            said = "; ".join(filter(None, beside))
            told_as = f"{_render_type(root.annotation)}{f'  # {said}' if said else ''}"
            lines.append(f"  {name} is {told_as}")
        else:
            doc = _first_line(named)
            lines.append(f"  {name} is an object of:{f'  # {doc}' if doc else ''}")
            lines += _render_fields(named, "    ")
        held += [n for f in named.model_fields.values() for n in _named(f.annotation)]
    return "\n".join(lines)


def _render_fields(spec: Spec, indent: str) -> list[str]:
    lines = []
    keys = field_keys(spec)
    for name, field in spec.model_fields.items():
        # a path is said as the nesting it reads, `report["summary"]`: a dotted key would read as one key
        first, *rest = keys[name]
        key = _said(str(first)) + "".join(f"[{_quoted(k)}]" for k in rest)
        line = f"{indent}{key}: {_render_type(field.annotation)}"
        if not field.is_required():
            try:
                default = field.get_default(call_default_factory=True)
            except (
                ValueError
            ):  # a factory that reads the validated data: nothing to show before then
                line += " = (computed)"
            else:
                line += f" = {default!r}"
        if said := _remarks(field.description, field.metadata):
            line += f"  # {said}"
        lines.append(line)
    return lines


class Operable:
    """Everything that may be operated: Specs by name, in registration order. An actor's Operable is
    what it has handlers for; a profile's is a `subset(...)` of its actor's."""

    def __init__(self, specs: Iterable[Spec] = ()):
        self._specs: dict[str, Spec] = {}
        for spec in specs:
            self.add(spec)

    def add(self, spec: Spec) -> str:
        name = spec_name(spec)
        existing = self._specs.get(name)
        if existing is not None and existing is not spec:
            raise ValueError(f"spec {name!r} is already registered by {existing.__qualname__}")
        self._specs[name] = spec
        return name

    def get(self, name: str) -> Spec | None:
        return self._specs.get(name)

    def __contains__(self, name: object) -> bool:
        return name in self._specs

    def __iter__(self) -> Iterator[str]:
        return iter(self._specs)

    def __len__(self) -> int:
        return len(self._specs)

    def names(self) -> frozenset[str]:
        return frozenset(self._specs)

    def subset(self, names: Iterable[str]) -> Operable:
        names = list(names)  # read once: a generator would be spent by the check below
        missing = sorted(set(names) - set(self._specs))
        if missing:
            raise KeyError(f"specs not registered here: {missing}")
        return Operable(self._specs[n] for n in names)

    def guidance(self) -> str:
        """The prompt section listing everything this registry lets be said, in registration order."""
        return "\n\n".join(render_guidance(s) for s in self._specs.values())
