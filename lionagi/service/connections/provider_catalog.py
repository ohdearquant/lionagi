# SPDX-License-Identifier: Apache-2.0

"""Provider catalog: immutable provider declarations and their composition.

A provider declares itself with a :class:`ProviderFragment`; a set of fragments is composed
into one immutable :class:`ProviderCatalog` by :func:`compose_provider_catalog`. The module
is provider-neutral and imports only the standard library and the provider contract errors:
it never imports an endpoint implementation or the endpoint registry, and it never calls an
endpoint factory.

Key rules mirror the ones ``EndpointRegistry.register`` applies today: a provider key and its
aliases are stored on the fragment as ``strip().lower()``, with repeated aliases and any alias
equal to the key dropped; a provider is looked up by its lowercased name only (padded names do
not match); and endpoint names, whose keys and aliases are stored as given, are compared
exactly against an endpoint key or one of its aliases. Like the registry, an empty endpoint
name selects a default (here the provider's ``default_endpoint``) and an unmatched name
selects the provider's only endpoint when it declares exactly one.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from lionagi._provider_errors import ProviderCollisionError, ProviderContractVersionError

__all__ = (
    "SUPPORTED_CONTRACT_VERSIONS",
    "DependencyRequirement",
    "EndpointDeclaration",
    "ProviderCatalog",
    "ProviderFragment",
    "ProviderManifest",
    "compose_provider_catalog",
)

SUPPORTED_CONTRACT_VERSIONS: tuple[int, ...] = (1,)
"""Contract versions this module can compose; read at composition time."""

_ENDPOINT_KINDS: tuple[str, ...] = ("api", "agentic")


# --- shape helpers -------------------------------------------------------------


def _check_str(owner: str, name: str, value: object) -> None:
    """Require a non-blank ``str``; raise ``TypeError`` or ``ValueError`` naming the field."""
    if not isinstance(value, str):
        raise TypeError(f"{owner}.{name} must be a str; got {type(value).__name__}")
    if not value.strip():
        raise ValueError(f"{owner}.{name} must not be empty")


def _items(owner: str, name: str, value: object) -> tuple[Any, ...]:
    """Return the items of a sequence-like value; a bare string or a mapping is rejected."""
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise TypeError(
            f"{owner}.{name} must be a tuple or list of values; got {type(value).__name__}"
        )
    return tuple(value)


def _str_tuple(owner: str, name: str, value: object) -> tuple[str, ...]:
    """Return ``value`` as a tuple of non-blank strings."""
    items = _items(owner, name, value)
    for item in items:
        if not isinstance(item, str):
            raise TypeError(f"{owner}.{name} must contain only str; got {type(item).__name__}")
        if not item.strip():
            raise ValueError(f"{owner}.{name} must not contain an empty string")
    return items


def _typed_tuple(owner: str, name: str, value: object, kind: type) -> tuple[Any, ...]:
    """Return ``value`` as a tuple whose items are all instances of ``kind``."""
    items = _items(owner, name, value)
    for item in items:
        if not isinstance(item, kind):
            raise TypeError(
                f"{owner}.{name} must contain only {kind.__name__} instances; "
                f"got {type(item).__name__}"
            )
    return items


def _frozen_mapping(owner: str, name: str, value: object) -> Mapping[str, Any]:
    """Return a read-only view over a shallow copy of a mapping with non-blank ``str`` keys."""
    if not isinstance(value, Mapping):
        raise TypeError(f"{owner}.{name} must be a mapping; got {type(value).__name__}")
    copy = dict(value)
    for key in copy:
        if not isinstance(key, str):
            raise TypeError(f"{owner}.{name} keys must be str; got {type(key).__name__}")
        if not key.strip():
            raise ValueError(f"{owner}.{name} must not contain an empty key")
    return MappingProxyType(copy)


def _normalize_key(value: str) -> str:
    """Normalize a provider key or alias the way ``EndpointRegistry.register`` stores it."""
    return value.strip().lower()


# --- declaration types ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DependencyRequirement:
    """One distribution an endpoint needs, and how to tell the user to install it.

    ``import_roots`` are the top-level module names the distribution provides, each a valid
    Python identifier (no dots or spaces); ``version_constraint`` is a requirement specifier
    or ``None`` for any version; ``install_hint`` is the non-blank text shown to a user who
    needs to install the distribution. Requirements are hashable.
    """

    distribution: str
    import_roots: tuple[str, ...]
    version_constraint: str | None
    install_hint: str

    def __post_init__(self) -> None:
        _check_str("DependencyRequirement", "distribution", self.distribution)
        import_roots = _str_tuple("DependencyRequirement", "import_roots", self.import_roots)
        for root in import_roots:
            if not root.isidentifier():
                raise ValueError(
                    "DependencyRequirement.import_roots must contain top-level module names; "
                    f"got {root!r}"
                )
        object.__setattr__(self, "import_roots", import_roots)
        if self.version_constraint is not None and not isinstance(self.version_constraint, str):
            raise TypeError(
                "DependencyRequirement.version_constraint must be a str or None; "
                f"got {type(self.version_constraint).__name__}"
            )
        _check_str("DependencyRequirement", "install_hint", self.install_hint)


@dataclass(frozen=True, slots=True)
class EndpointDeclaration:
    """One endpoint a provider offers.

    ``kind`` is ``"api"`` or ``"agentic"``. ``factory`` takes no arguments and returns the
    endpoint; the catalog stores it and never calls it. ``settings`` is the settings
    specification, kept as a read-only view over a shallow copy of the mapping given:
    replacing a top-level entry of the caller's mapping does not change it, but nested
    values are the caller's own objects, not copies. Declarations are unhashable, because
    they hold a mapping.
    """

    __hash__ = None

    key: str
    aliases: tuple[str, ...]
    kind: str
    factory: Callable[[], Any]
    requirements: tuple[DependencyRequirement, ...]
    settings: Mapping[str, object]
    diagnostic_id: str

    def __post_init__(self) -> None:
        _check_str("EndpointDeclaration", "key", self.key)
        object.__setattr__(
            self, "aliases", _str_tuple("EndpointDeclaration", "aliases", self.aliases)
        )
        if self.kind not in _ENDPOINT_KINDS:
            raise ValueError(
                f"EndpointDeclaration.kind must be one of {', '.join(_ENDPOINT_KINDS)}; "
                f"got {self.kind!r}"
            )
        if not callable(self.factory):
            raise TypeError("EndpointDeclaration.factory must be callable")
        object.__setattr__(
            self,
            "requirements",
            _typed_tuple(
                "EndpointDeclaration", "requirements", self.requirements, DependencyRequirement
            ),
        )
        object.__setattr__(
            self, "settings", _frozen_mapping("EndpointDeclaration", "settings", self.settings)
        )
        _check_str("EndpointDeclaration", "diagnostic_id", self.diagnostic_id)


@dataclass(frozen=True, slots=True)
class ProviderFragment:
    """One provider: its key and aliases, its endpoints and its context-window metadata.

    ``key`` and ``aliases`` are stored canonical: each is ``strip().lower()``, repeated
    aliases and any alias equal to the key are dropped, and the first occurrence order is
    kept. ``default_endpoint`` is the key of one of ``endpoints``. ``context_windows`` maps a
    model name fragment to a positive token count; each key is a lowercase fragment with no
    surrounding whitespace, because it is matched against the lowercased model name, and a
    key written any other way is refused. ``None`` states that the provider's window
    metadata is unknown. ``contract_version`` is stored as given: composition and catalog
    construction check it. Fragments are unhashable, because they hold mappings.
    """

    __hash__ = None

    contract_version: object
    key: str
    aliases: tuple[str, ...]
    endpoints: tuple[EndpointDeclaration, ...]
    default_endpoint: str
    context_windows: Mapping[str, int] | None

    def __post_init__(self) -> None:
        _check_str("ProviderFragment", "key", self.key)
        key = _normalize_key(self.key)
        aliases = _str_tuple("ProviderFragment", "aliases", self.aliases)
        object.__setattr__(self, "key", key)
        object.__setattr__(
            self,
            "aliases",
            tuple(dict.fromkeys(a for a in map(_normalize_key, aliases) if a != key)),
        )
        endpoints = _typed_tuple(
            "ProviderFragment", "endpoints", self.endpoints, EndpointDeclaration
        )
        if not endpoints:
            raise ValueError("ProviderFragment.endpoints must not be empty")
        object.__setattr__(self, "endpoints", endpoints)
        _check_str("ProviderFragment", "default_endpoint", self.default_endpoint)
        if self.default_endpoint not in {endpoint.key for endpoint in endpoints}:
            raise ValueError(
                f"ProviderFragment.default_endpoint {self.default_endpoint!r} "
                "names none of the endpoint keys"
            )
        if self.context_windows is not None:
            windows = _frozen_mapping("ProviderFragment", "context_windows", self.context_windows)
            for model, window in windows.items():
                if model != _normalize_key(model):
                    raise ValueError(
                        f"ProviderFragment.context_windows key {model!r} must be lowercase "
                        "with no surrounding whitespace"
                    )
                if isinstance(window, bool) or not isinstance(window, int):
                    raise TypeError(
                        f"ProviderFragment.context_windows[{model!r}] must be a positive int; "
                        f"got {type(window).__name__}"
                    )
                if window < 1:
                    raise ValueError(
                        f"ProviderFragment.context_windows[{model!r}] must be a positive int; "
                        f"got {window}"
                    )
            object.__setattr__(self, "context_windows", windows)


def _context_window_order(
    owner: str, source: str, order: object, fragments: tuple[ProviderFragment, ...]
) -> tuple[str, ...]:
    """Return ``order`` as a tuple of provider keys, checked against ``fragments``.

    An empty order is valid and means fragment order. A non-empty one names only keys of
    ``fragments``, names none twice and names every fragment whose ``context_windows`` is not
    ``None``; anything else raises ``ValueError`` naming ``source`` and the offending key.
    """
    names = _str_tuple(owner, "context_window_order", order)
    if not names:
        return names
    keys = {fragment.key for fragment in fragments}
    seen: set[str] = set()
    for name in names:
        if name not in keys:
            raise ValueError(
                f"{owner}.context_window_order names {name!r}, which is not the key of any "
                f"fragment from {source!r}"
            )
        if name in seen:
            raise ValueError(
                f"{owner}.context_window_order names {name!r} more than once; source {source!r}"
            )
        seen.add(name)
    for fragment in fragments:
        if fragment.context_windows is not None and fragment.key not in seen:
            raise ValueError(
                f"{owner}.context_window_order leaves out {fragment.key!r}, whose fragment "
                f"from {source!r} declares context windows"
            )
    return names


@dataclass(frozen=True, slots=True)
class ProviderManifest:
    """A named set of provider fragments sharing one contract version.

    ``source`` is the stable identity of whoever supplied the fragments; composition errors
    carry it. ``contract_version`` is stored as given: composition checks it.
    ``context_window_order`` is the order in which a catalog composed from the manifest scans
    its fragments' context windows, after any hinted provider. Empty means fragment order;
    otherwise it names fragment keys, none twice, and every fragment whose ``context_windows``
    is not ``None``, and anything else raises ``ValueError`` naming the source and the key.
    Manifests are unhashable, as the fragments they hold are.
    """

    __hash__ = None

    contract_version: object
    source: str
    fragments: tuple[ProviderFragment, ...]
    context_window_order: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _check_str("ProviderManifest", "source", self.source)
        fragments = _typed_tuple("ProviderManifest", "fragments", self.fragments, ProviderFragment)
        object.__setattr__(self, "fragments", fragments)
        order = _context_window_order(
            "ProviderManifest", self.source, self.context_window_order, fragments
        )
        object.__setattr__(self, "context_window_order", order)


# --- composition ---------------------------------------------------------------


def _provider_owner(fragment: ProviderFragment, position: int, source: str) -> str:
    """Name a provider declaration by its key, its position in the input and its source."""
    return f"{fragment.key} #{position} ({source})"


def _endpoint_owner(
    fragment: ProviderFragment, endpoint: EndpointDeclaration, position: int, source: str
) -> str:
    """Name an endpoint declaration by provider, endpoint key, position in its provider, source."""
    return f"{fragment.key}/{endpoint.key} #{position} ({source})"


def _reject_repeated_declarations(providers: tuple[ProviderFragment, ...], source: str) -> None:
    """Raise when one declaration object appears twice in the input."""
    seen_fragments: dict[int, str] = {}
    for position, fragment in enumerate(providers):
        owner = _provider_owner(fragment, position, source)
        first = seen_fragments.get(id(fragment))
        if first is not None:
            raise ProviderCollisionError(
                key=fragment.key,
                kind="duplicate_declaration",
                first_owner=first,
                second_owner=owner,
            )
        seen_fragments[id(fragment)] = owner
    seen_endpoints: dict[int, str] = {}
    for fragment in providers:
        for position, endpoint in enumerate(fragment.endpoints):
            owner = _endpoint_owner(fragment, endpoint, position, source)
            first = seen_endpoints.get(id(endpoint))
            if first is not None:
                raise ProviderCollisionError(
                    key=endpoint.key,
                    kind="duplicate_declaration",
                    first_owner=first,
                    second_owner=owner,
                )
            seen_endpoints[id(endpoint)] = owner


def _index_providers(
    providers: tuple[ProviderFragment, ...], source: str
) -> dict[str, ProviderFragment]:
    """Map every normalized provider key and alias to its fragment, refusing any collision.

    Keys and aliases share one namespace. A fragment holds its key and aliases canonical and
    distinct, so only claims made by different fragments collide.
    """
    claims: dict[str, tuple[int, bool, str]] = {}
    by_name: dict[str, ProviderFragment] = {}
    for position, fragment in enumerate(providers):
        owner = _provider_owner(fragment, position, source)
        names = [(fragment.key, True)]
        names.extend((alias, False) for alias in fragment.aliases)
        for name, is_key in names:
            held = claims.get(name)
            if held is None:
                claims[name] = (position, is_key, owner)
                by_name[name] = fragment
            elif held[0] != position:
                raise ProviderCollisionError(
                    key=name,
                    kind="provider" if is_key and held[1] else "provider_alias",
                    first_owner=held[2],
                    second_owner=owner,
                )
    return by_name


def _index_endpoints(fragment: ProviderFragment, source: str) -> dict[str, EndpointDeclaration]:
    """Map every endpoint key and alias of one provider to its declaration.

    Endpoint keys and aliases share one namespace per provider and are matched exactly.
    """
    claims: dict[str, tuple[int, str]] = {}
    index: dict[str, EndpointDeclaration] = {}
    for position, endpoint in enumerate(fragment.endpoints):
        owner = _endpoint_owner(fragment, endpoint, position, source)
        for name in dict.fromkeys((endpoint.key, *endpoint.aliases)):
            held = claims.get(name)
            if held is None:
                claims[name] = (position, owner)
                index[name] = endpoint
            elif held[0] != position:
                raise ProviderCollisionError(
                    key=name, kind="endpoint", first_owner=held[1], second_owner=owner
                )
    return index


def _longest_match(model_lower: str, windows: Mapping[str, int]) -> int | None:
    """Window of the longest key contained in ``model_lower``; the first declared key wins ties."""
    best: int | None = None
    best_length = 0
    for key, window in windows.items():
        if key in model_lower and len(key) > best_length:
            best = window
            best_length = len(key)
    return best


@dataclass(slots=True)
class _ActivationState:
    """Private to one composition. Declarations stay alive for its entire lifetime."""

    condition: threading.Condition = field(default_factory=threading.Condition)
    outcomes: dict[int, type | Exception] = field(default_factory=dict)
    # Only the bundled registry translates factory errors and publishes classes.
    automatic_failures: dict[int, Exception] = field(default_factory=dict)
    owners: dict[int, int] = field(default_factory=dict)  # declaration id -> factory thread
    waiting: dict[int, int] = field(default_factory=dict)  # thread -> awaited declaration id


@dataclass(frozen=True, slots=True)
class ProviderCatalog:
    """An immutable, validated set of provider fragments from one source.

    Build it with :func:`compose_provider_catalog`. Construction, by either route, refuses a
    fragment whose contract version is not supported (``ProviderContractVersionError``) and
    any key collision, so a catalog never holds an unsupported fragment or two claimants for
    one name; the version check comes first. ``providers`` keeps the order the fragments were
    declared in; two catalogs composed from equal input compare equal. ``context_window_order``
    fixes the order :meth:`context_window` scans the fragments in: empty means ``providers``
    order, otherwise it follows the rules of ``ProviderManifest.context_window_order`` and a
    violation raises ``ValueError`` naming the source and the key. That check runs after the
    version check, the repeated-declaration check and the provider key and alias collisions,
    and before endpoint keys are indexed. Catalogs are unhashable, as the fragments they
    hold are.
    """

    __hash__ = None

    providers: tuple[ProviderFragment, ...]
    source: str
    context_window_order: tuple[str, ...] = ()
    _providers_by_name: Mapping[str, ProviderFragment] = field(
        init=False, repr=False, compare=False
    )
    _endpoints_by_provider: Mapping[str, Mapping[str, EndpointDeclaration]] = field(
        init=False, repr=False, compare=False
    )
    _window_scan: tuple[ProviderFragment, ...] = field(init=False, repr=False, compare=False)
    _activation: _ActivationState = field(
        default_factory=_ActivationState, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        _check_str("ProviderCatalog", "source", self.source)
        providers = _typed_tuple("ProviderCatalog", "providers", self.providers, ProviderFragment)
        for fragment in providers:
            _require_supported_version(self.source, fragment.contract_version)
        object.__setattr__(self, "providers", providers)
        _reject_repeated_declarations(providers, self.source)
        by_name = _index_providers(providers, self.source)
        order = _context_window_order(
            "ProviderCatalog", self.source, self.context_window_order, providers
        )
        scan = providers
        if order:
            by_key = {fragment.key: fragment for fragment in providers}
            scan = tuple(by_key[key] for key in order)
        endpoints = {
            fragment.key: MappingProxyType(_index_endpoints(fragment, self.source))
            for fragment in providers
        }
        object.__setattr__(self, "_providers_by_name", MappingProxyType(by_name))
        object.__setattr__(self, "_endpoints_by_provider", MappingProxyType(endpoints))
        object.__setattr__(self, "context_window_order", order)
        object.__setattr__(self, "_window_scan", scan)

    def fragment(self, key_or_alias: str) -> ProviderFragment | None:
        """Return the fragment whose key or alias equals the lowercased name, else ``None``."""
        return self._providers_by_name.get(key_or_alias.lower())

    def endpoint(
        self, provider: str, endpoint_key_or_alias: str | None = None
    ) -> EndpointDeclaration | None:
        """Return one endpoint of a provider, or ``None`` when no endpoint is selected.

        ``provider`` is matched like :meth:`fragment`. The endpoint name follows the matching
        ``EndpointRegistry`` applies to a provider's registered endpoints, with the provider's
        ``default_endpoint`` standing in for its first registered one:

        * ``None`` or ``""`` selects the provider's default endpoint.
        * A non-empty name equal to an endpoint key or alias, compared exactly, selects that
          endpoint.
        * Any other non-empty name selects the provider's only endpoint when it declares
          exactly one, and gives ``None`` otherwise.
        """
        fragment = self.fragment(provider)
        if fragment is None:
            return None
        endpoints = self._endpoints_by_provider[fragment.key]
        if not endpoint_key_or_alias:
            return endpoints[fragment.default_endpoint]
        matched = endpoints.get(endpoint_key_or_alias)
        if matched is None and len(fragment.endpoints) == 1:
            return fragment.endpoints[0]
        return matched

    def context_window(self, model: str, provider: str | None = None) -> int | None:
        """Return the context window declared for ``model``, or ``None`` when none matches.

        The window of the longest key contained in the lowercased model name wins, and the
        first declared key wins a tie. The hinted provider's mapping is tried first, then
        every provider's mapping in ``context_window_order`` (declared fragment order when
        that is empty); a provider whose ``context_windows`` is ``None`` contributes nothing.
        No default is ever returned: a caller that needs an estimate keeps its own.
        """
        model_lower = model.lower()
        ordered: list[ProviderFragment] = []
        hinted = self.fragment(provider) if provider else None
        if hinted is not None:
            ordered.append(hinted)
        ordered.extend(fragment for fragment in self._window_scan if fragment is not hinted)
        for fragment in ordered:
            if fragment.context_windows:
                window = _longest_match(model_lower, fragment.context_windows)
                if window is not None:
                    return window
        return None


def _require_supported_version(source: str, version: object) -> None:
    """Raise ``ProviderContractVersionError`` unless ``version`` is a supported ``int``."""
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version not in SUPPORTED_CONTRACT_VERSIONS
    ):
        raise ProviderContractVersionError(
            source=source, expected=SUPPORTED_CONTRACT_VERSIONS, observed=version
        )


def compose_provider_catalog(
    fragments: Iterable[ProviderFragment] | ProviderManifest,
    *,
    source: str | None = None,
    context_window_order: Iterable[str] | None = None,
) -> ProviderCatalog:
    """Compose provider fragments into one immutable catalog.

    ``fragments`` is an iterable of :class:`ProviderFragment` or a :class:`ProviderManifest`.
    For a manifest, ``source`` may be left out (``None``), which means the manifest's own
    source; an explicit ``source`` must equal it, and the manifest's version must agree with
    every fragment's. For an iterable of fragments, ``source`` is required, because it names
    who supplied them in collision and version errors; leaving it out raises ``TypeError``.
    ``context_window_order`` is the order in which the catalog scans the fragments' context
    windows after any hinted provider (see ``ProviderManifest``); for fragments it defaults to
    empty, which means fragment order. For a manifest it defaults to the manifest's own order,
    and an explicit value that differs raises ``ValueError``.
    Every declared contract version is checked first, ahead of the source comparison, and
    nothing else about the declarations is examined until all of them pass: a missing,
    non-``int``, ``bool`` or unsupported version raises ``ProviderContractVersionError``, and
    so does a fragment whose version differs from its manifest's. Then a ``source`` that
    differs from the manifest's raises ``ValueError``, and so does an explicit
    ``context_window_order`` that differs from the manifest's. Then repeated declarations and
    provider key and alias collisions raise ``ProviderCollisionError`` naming both claimants.
    For fragments composed directly, the order is checked next, a violation raising
    ``ValueError`` naming the source and the key; a manifest has already checked its own.
    Last, endpoint key collisions raise ``ProviderCollisionError`` too. The result never depends
    on declaration order beyond ``providers`` keeping it and, while ``context_window_order``
    is empty, the order context windows are scanned in; an empty input gives a valid empty
    catalog.
    """
    if source is not None:
        _check_str("compose_provider_catalog", "source", source)
    manifest: ProviderManifest | None = None
    if isinstance(fragments, ProviderManifest):
        manifest = fragments
        declared = manifest.fragments
        if source is None:
            source = manifest.source
    else:
        if source is None:
            raise TypeError(
                "compose_provider_catalog.source is required when composing fragments "
                "directly; it names who supplied them in collision and version errors"
            )
        declared = _typed_tuple(
            "compose_provider_catalog", "fragments", fragments, ProviderFragment
        )

    if manifest is not None:
        _require_supported_version(source, manifest.contract_version)
    for fragment in declared:
        _require_supported_version(source, fragment.contract_version)
    if manifest is not None:
        for fragment in declared:
            if fragment.contract_version != manifest.contract_version:
                raise ProviderContractVersionError(
                    source=source,
                    expected=(manifest.contract_version,),
                    observed=fragment.contract_version,
                )
        if manifest.source != source:
            raise ValueError(
                f"source {source!r} does not match the manifest source {manifest.source!r}"
            )
        if context_window_order is not None:
            explicit = _str_tuple(
                "compose_provider_catalog", "context_window_order", context_window_order
            )
            if explicit != manifest.context_window_order:
                raise ValueError(
                    f"context_window_order {explicit!r} does not match the manifest's "
                    f"context_window_order {manifest.context_window_order!r}"
                )
        context_window_order = manifest.context_window_order

    return ProviderCatalog(
        providers=declared,
        source=source,
        context_window_order=() if context_window_order is None else context_window_order,
    )
