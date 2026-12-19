# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
import os
import sys
import threading
import warnings
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel

from lionagi._deprecation import REMOVAL_RELEASE
from lionagi.ln import (
    HashAlgorithm,
    compute_hash,
    copy,
    hash_file,
    import_module,
    is_import_installed,
)
from lionagi.ln.types import Enum

if TYPE_CHECKING:
    from collections.abc import Iterator

    from lionagi._feature_errors import MissingFeatureError
    from lionagi._provider_errors import ProviderActivationError

    from .provider_catalog import EndpointDeclaration, ProviderCatalog, ProviderFragment

__all__ = (
    "EndpointType",
    "EndpointMeta",
    "EndpointRegistry",
    "ProviderAliasCollisionError",
    "ProviderNotFoundError",
    "register_endpoint",
)

logger = logging.getLogger(__name__)

# The module that registers the test-only scripted provider, and the feature name the
# registry's typed absence errors carry.
_SCRIPTED_MODULE = "lionagi.testing._endpoint"
_PROVIDERS_FEATURE = "providers"

# The packages whose frames a selection warning never names. It looks past the first two to
# the line that called into them, and stays silent when that line is in the third.
_UNNAMED_PACKAGES = (
    "lionagi",  # the selection is made inside it
    "pydantic",  # Session builds its Branch inside the pydantic model constructor
    "lionhub",  # its own selections stay silent until it selects explicitly
)
_SILENT_PACKAGES = ("lionhub",)

# The reason every automatic selection warning gives; tests filter the warning by it.
_NO_CATALOG_REASON = "because no provider_catalog was passed"

# (mtime_ns, ctime_ns, size, inode) for one file -- see _plugin_entry_stat.
# A cheap first gate only; see _plugin_entry_digest for the correctness guarantee.
_FileStat = tuple[int, int, int, int]

# The manifest digest and every declared path's digest for one plugin entry --
# see _plugin_entry_digest.
_ContentDigest = tuple[str, tuple[tuple[str, str], ...]]

# Manifest metadata, every manifest-declared path's metadata, and the user
# settings source mtime -- see _plugin_entry_stat.
_PluginStatSignature = tuple[_FileStat, tuple[tuple[str, _FileStat], ...], int | None]


class ProviderAliasCollisionError(ValueError):
    """A provider or provider-alias string is already claimed by a different canonical provider."""


class ProviderNotFoundError(ValueError):
    """No registered endpoint matches the requested provider, and no fallback was authorized."""


class EndpointType(Enum):
    API = "api"
    AGENTIC = "agentic"


@dataclass(frozen=True, slots=True)
class EndpointMeta:
    """Injected onto endpoint classes as ``_ENDPOINT_META``; drives auto-generated ``EndpointConfig``."""

    provider: str
    endpoint: str
    endpoint_type: EndpointType
    aliases: tuple[str, ...] = ()
    provider_aliases: tuple[str, ...] = ()
    options: type[BaseModel] | None = None
    base_url: str | None = None
    auth_type: str | None = None
    content_type: str | None = None
    api_key_env: str | None = None

    def create_config(self, **overrides: Any):
        from .endpoint_config import EndpointConfig

        api_key_explicit = "api_key" in overrides
        is_agentic = self.endpoint_type == EndpointType.AGENTIC
        api_key: Any = "internal" if is_agentic else None
        if not is_agentic and self.api_key_env and "api_key" not in overrides:
            api_key = self.api_key_env
        defaults = dict(
            name=f"{self.provider}_{self.endpoint}",
            provider=self.provider,
            base_url=self.base_url or ("internal" if is_agentic else ""),
            endpoint=self.endpoint,
            api_key=api_key,
            api_key_env=None if is_agentic else self.api_key_env,
            request_options=self.options,
            timeout=3600 if is_agentic else 600,
            auth_type=self.auth_type or ("bearer" if not is_agentic else "bearer"),
            content_type=self.content_type or "application/json",
            method="POST",
        )
        defaults.update(overrides)
        config = EndpointConfig(**defaults)
        config._api_key_explicit = api_key_explicit
        return config


@dataclass(frozen=True, slots=True)
class _FailedProvider:
    """A provider the bundled catalog declares whose activation failed when the registry loaded.

    ``names`` holds the provider's key and aliases; ``error`` is the typed error activating its
    declaration raised: a ``ProviderActivationError``, or a ``MissingFeatureError`` when a
    declared dependency is not installed.
    """

    provider: str
    names: tuple[str, ...]
    error: ProviderActivationError | MissingFeatureError


class _RegistryEntry:
    __slots__ = (
        "meta",
        "cls",
        "plugin_name",
        "plugin_target",
        "_validated_generation",
        "_validated_stat",
        "_validated_digest",
    )

    def __init__(self, meta: EndpointMeta, cls: type):
        self.meta = meta
        self.cls = cls
        self.plugin_name: str | None = None
        self.plugin_target: str | None = None
        # Fast-path cache for _revalidate_plugin_entry: the PluginRegistry
        # snapshot generation, full plugin stat signature, and the entry's
        # manifest + all-declared-path content digests as of the last clean
        # activate_target() call. See _revalidate_plugin_entry.
        self._validated_generation: int | None = None
        self._validated_stat: _PluginStatSignature | None = None
        self._validated_digest: _ContentDigest | None = None


@dataclass(slots=True)
class _ProviderRegistration:
    source: tuple[str, str]
    entries: list[_RegistryEntry]
    owners: dict[str, str]


@dataclass(slots=True)
class _ProviderLoad:
    owner: int
    done: threading.Event
    digest: str | None
    published: bool = False


_AliasSources = dict[str, set[tuple[str | None, str | None]]]


class EndpointRegistry:
    _entries: ClassVar[list[_RegistryEntry]] = []
    _loaded: ClassVar[bool] = False
    _lock: ClassVar[threading.RLock] = threading.RLock()
    _plugin_registration: ClassVar[threading.local] = threading.local()
    _loading: ClassVar[dict[tuple[str, str], _ProviderLoad]] = {}

    # Canonical alias string (provider name or provider_alias, lowercased) ->
    # the canonical provider name that first claimed it. Lets a provider
    # register any number of endpoints under its own name (expected: openai
    # alone owns half a dozen entries) while still catching a *different*
    # provider trying to claim a name or alias someone else already owns.
    _alias_owners: ClassVar[dict[str, str]] = {}
    # Distinct targets can share a provider while declaring different subsets of its aliases.
    _alias_sources: ClassVar[_AliasSources] = {}

    # The bundled-catalog providers whose activation failed in the last full load, in catalog
    # order. Only the full load (``_ensure_loaded``) fills it.
    _failed: ClassVar[tuple[_FailedProvider, ...]] = ()

    @classmethod
    def register(
        cls,
        provider: str,
        endpoint: str,
        aliases: list[str] | None = None,
        endpoint_type: EndpointType = EndpointType.API,
        provider_aliases: list[str] | None = None,
        options: type[BaseModel] | None = None,
        base_url: str | None = None,
        auth_type: str | None = None,
        content_type: str | None = None,
        api_key_env: str | None = None,
    ):
        canonical_provider = provider.strip().lower()
        canonical_provider_aliases = tuple(
            dict.fromkeys(a.strip().lower() for a in (provider_aliases or ()))
        )

        def decorator(endpoint_cls: type) -> type:
            active = getattr(cls._plugin_registration, "active", ())
            pending = active[-1] if active else None
            provenance = pending.source if pending else None
            try:
                cls._refuse_declared_provider(
                    endpoint_cls, canonical_provider, canonical_provider_aliases
                )
            except ProviderAliasCollisionError as exc:
                if provenance is None:
                    raise
                # A plugin provider module keeps running: only the refused class is skipped,
                # so the module's other endpoints still register.
                logger.warning(
                    "plugin %r provider module %r rejected endpoint class %r: %s",
                    provenance[0],
                    provenance[1],
                    endpoint_cls.__qualname__,
                    exc,
                )
                return endpoint_cls
            meta = EndpointMeta(
                provider=canonical_provider,
                endpoint=endpoint,
                endpoint_type=endpoint_type,
                aliases=tuple(aliases or ()),
                provider_aliases=canonical_provider_aliases,
                options=options,
                base_url=base_url,
                auth_type=auth_type,
                content_type=content_type,
                api_key_env=api_key_env,
            )
            endpoint_cls._ENDPOINT_META = meta
            entry = _RegistryEntry(meta=meta, cls=endpoint_cls)
            if provenance is not None:
                entry.plugin_name, entry.plugin_target = provenance
            # Claim and append together. A provider module must finish before anyone
            # can see even its first declaration.
            with cls._lock:
                owners = pending.owners if pending else cls._alias_owners
                entries = pending.entries if pending else cls._entries
                cls._claim_provider_identity(owners, entry, None if pending else cls._alias_sources)
                entries.append(entry)
            return endpoint_cls

        return decorator

    @classmethod
    def _refuse_declared_provider(
        cls, endpoint_cls: type, provider: str, provider_aliases: tuple[str, ...]
    ) -> None:
        """Enforce the bundled name ownership documented in docs/internals/core.md#endpointregistry-match."""
        catalog, _ = cls._bundled_catalog()
        if catalog is None:
            return
        implementation = f"{endpoint_cls.__module__}:{endpoint_cls.__qualname__}"
        for name in (provider, *provider_aliases):
            fragment = catalog.fragment(name)
            if fragment is None or any(
                declaration.diagnostic_id == implementation for declaration in fragment.endpoints
            ):
                continue
            raise ProviderAliasCollisionError(
                f"provider name {name!r} is declared by the bundled provider catalog for "
                f"provider {fragment.key!r}; only that provider's own endpoints can register "
                f"under it"
            )

    @classmethod
    def _claim_provider_identity(
        cls, owners: dict[str, str], entry: _RegistryEntry, sources: _AliasSources | None
    ) -> None:
        """Check every key before claiming any. Staging never changes the published index."""
        provider, provider_aliases = entry.meta.provider, entry.meta.provider_aliases
        for key in (provider, *provider_aliases):
            owner = owners.get(key)
            if owner is not None and owner != provider:
                raise ProviderAliasCollisionError(
                    f"provider alias {key!r} is already registered to provider "
                    f"{owner!r}; cannot also register it for provider {provider!r}"
                )
        cls._index_entry(owners, entry, sources)

    @staticmethod
    def _index_entry(
        owners: dict[str, str], entry: _RegistryEntry, sources: _AliasSources | None
    ) -> None:
        source = (entry.plugin_name, entry.plugin_target)
        for key in (entry.meta.provider, *entry.meta.provider_aliases):
            owners.setdefault(key, entry.meta.provider)
            if sources is not None:
                sources.setdefault(key, set()).add(source)

    @classmethod
    def _remove_entries(cls, entries: list[_RegistryEntry]) -> None:
        """Drop ``entries`` from ``_entries`` and rebuild ``_alias_owners``. Must run
        under ``cls._lock``; every alias must still have a registration."""
        if not entries:
            return
        drop = {id(e) for e in entries}
        kept = [e for e in cls._entries if id(e) not in drop]
        sources: _AliasSources = {}
        owners = cls._owners_for(kept, sources)
        cls._entries[:] = kept
        cls._alias_owners = owners
        cls._alias_sources = sources

    @classmethod
    def _owners_for(
        cls, entries: list[_RegistryEntry], sources: _AliasSources | None = None
    ) -> dict[str, str]:
        """Keep the first owner of each surviving provider name and alias."""
        owners: dict[str, str] = {}
        for entry in entries:
            cls._index_entry(owners, entry, sources)
        return owners

    @classmethod
    def match(
        cls,
        provider: str,
        endpoint: str = "",
        *,
        openai_compatible: bool = False,
        provider_catalog: ProviderCatalog | None = None,
        **kwargs,
    ) -> Any:
        """Select and instantiate an endpoint. An explicit catalog supplies its own declarations.

        Selection order, activation errors, and fallback behavior are documented in
        docs/internals/core.md#endpointregistry-match.

        A selection made with no ``provider_catalog`` from the bundled catalog, a runtime
        registration or a provider plugin emits a ``DeprecationWarning``: that automatic
        selection is removed in lionagi 2.0.0. The warning names the line that called into
        lionagi; a selection lionhub makes is not warned about.
        """
        if provider_catalog is not None:
            matched = cls._match_catalog(provider_catalog, provider, endpoint, kwargs)
            if matched is not None:
                return matched
            return cls._generic_endpoint(
                provider, endpoint, openai_compatible, kwargs, provider_catalog
            )

        # base_url with openai_compatible=True is the selection 2.0 keeps without a catalog.
        generic_pair = bool(openai_compatible and kwargs.get("base_url"))
        catalog, unavailable = cls._bundled_catalog()
        if catalog is not None:
            fragment = catalog.fragment(provider)
            if fragment is not None:
                # Selection uses the catalog even if a listing already loaded the class.
                declared = cls._match_declared(catalog, fragment, provider, endpoint, kwargs)
                if declared is not None:
                    cls._warn_automatic_selection(provider, "bundled", generic_pair)
                    return declared
                # The generic pair reaches the generic endpoint here and at 2.0 alike.
                if not generic_pair:
                    cls._warn_automatic_selection(provider, "bundled", False)
                return cls._generic_endpoint(provider, endpoint, openai_compatible, kwargs, None)

        matched = cls._match_registered(provider, endpoint, kwargs)
        if matched is None:
            # The scripted provider registers on the first lookup nothing else answered.
            _import_provider_module(_SCRIPTED_MODULE)
            matched = cls._match_registered(provider, endpoint, kwargs)
        if matched is None and cls._consult_plugin_providers():
            matched = cls._match_registered(provider, endpoint, kwargs)
        if matched is not None:
            cls._warn_automatic_selection(provider, "registered", generic_pair)
            return matched

        if unavailable is not None:
            raise cls._unavailable_catalog_error(unavailable, provider)
        return cls._generic_endpoint(provider, endpoint, openai_compatible, kwargs, None)

    @classmethod
    def _bundled_catalog(cls) -> tuple[ProviderCatalog | None, Exception | None]:
        """The catalog of the bundled provider manifest, or the typed error that kept it from
        loading, as ``(catalog, None)`` or ``(None, error)``. Reading the catalog imports no
        endpoint implementation."""
        from lionagi._feature_errors import MissingFeatureError
        from lionagi._provider_errors import ProviderActivationError, ProviderContractVersionError

        from ._provider_compat import default_provider_catalog

        try:
            return default_provider_catalog(), None
        except (
            MissingFeatureError,
            ProviderActivationError,
            ProviderContractVersionError,
        ) as error:
            return None, error

    @classmethod
    def _unavailable_catalog_error(cls, error: Exception, provider: str) -> Exception:
        """The error a selection raises when the bundled catalog could not load: ``error``
        itself, except that a ``MissingFeatureError`` is rebuilt with the requested
        ``provider`` named on it and chained from the same cause."""
        from lionagi._feature_errors import MissingFeatureError

        if not isinstance(error, MissingFeatureError):
            return error
        named = MissingFeatureError(
            feature=error.feature,
            missing_distribution=error.missing_distribution,
            install_hint=error.install_hint,
            extra=error.extra,
            requested_symbol=error.requested_symbol,
            provider=provider,
            endpoint=error.endpoint,
            reason=error.reason,
            source=error.source,
            import_root=error.name,
        )
        named.__cause__ = error.__cause__
        return named

    @classmethod
    def _match_declared(
        cls,
        catalog: ProviderCatalog,
        fragment: ProviderFragment,
        provider: str,
        endpoint: str,
        kwargs: dict[str, Any],
    ) -> Any | None:
        """Activate the selected declaration under the rules in docs/internals/core.md#endpointregistry-match."""
        declaration = catalog.endpoint(provider, endpoint)
        if declaration is None:
            cls._activate(catalog, fragment, catalog.endpoint(provider))
            return None
        endpoint_cls = cls._activate(catalog, fragment, declaration)
        try:
            return endpoint_cls(None, **kwargs)
        except ModuleNotFoundError as error:
            # Constructors check their optional dependency too: an endpoint can raise this
            # for a declared import root only when it is built.
            absent = cls._absent_dependency(catalog, fragment, declaration, error)
            if absent is None:
                raise
            raise absent from error

    @classmethod
    def _factory_result(
        cls, catalog: ProviderCatalog, fragment: ProviderFragment, declaration: EndpointDeclaration
    ) -> type | Exception:
        """Share the class or original failure within this composition.

        A validated catalog retains each declaration exactly once. Its identity
        covers all aliases, including the default, without conflating equal
        declarations owned by different providers.
        """
        state = catalog._activation
        key = id(declaration)
        caller = threading.get_ident()
        with state.condition:
            while key in state.owners:
                # Follow the wait chain before adding an edge. A factory can select
                # another endpoint whose owner is already waiting for this thread.
                owner = state.owners[key]
                while owner != caller:
                    pending = state.waiting.get(owner)
                    if pending is None or pending not in state.owners:
                        break
                    owner = state.owners[pending]
                else:
                    from lionagi._provider_errors import ProviderActivationError

                    raise ProviderActivationError(
                        provider=fragment.key,
                        endpoint=declaration.key,
                        source=catalog.source,
                        reason="cycle",
                    )
                state.waiting[caller] = key
                try:
                    state.condition.wait()
                finally:
                    del state.waiting[caller]
            if key in state.outcomes:
                return state.outcomes[key]
            state.owners[key] = caller

        # Run third-party code outside the condition. An interrupt leaves no
        # outcome, so a waiting caller can become the new owner.
        try:
            try:
                outcome = declaration.factory()
            except Exception as error:
                outcome = error.with_traceback(None)
            with state.condition:
                state.outcomes[key] = outcome
            return outcome
        finally:
            with state.condition:
                del state.owners[key]
                state.condition.notify_all()

    @classmethod
    def _activate(
        cls,
        catalog: ProviderCatalog,
        fragment: ProviderFragment,
        declaration: EndpointDeclaration,
        *,
        publish: bool = False,
    ) -> type:
        """Adapt the shared result for the bundled registry.

        Only a full listing publishes classes under the registry lock. A
        publication failure belongs to this facade. An explicit selection
        still sees the original factory result.
        """
        key = id(declaration)
        outcome = cls._factory_result(catalog, fragment, declaration)
        state = catalog._activation
        with state.condition:
            kept = state.automatic_failures.get(key)
        if kept is None:
            if not isinstance(outcome, Exception):
                try:
                    if publish:
                        meta = getattr(outcome, "_ENDPOINT_META", None)
                        if meta is not None and not any(e.cls is outcome for e in cls._entries):
                            entry = _RegistryEntry(meta, outcome)
                            cls._claim_provider_identity(
                                cls._alias_owners, entry, cls._alias_sources
                            )
                            cls._entries.append(entry)
                    return outcome
                except Exception as error:
                    outcome = error
            failure = cls._activation_failure(catalog, fragment, declaration, outcome)
            failure.with_traceback(None)
            with state.condition:
                first = key not in state.automatic_failures
                kept = state.automatic_failures.setdefault(key, failure)
            if first:
                cls._log_activation_failure(fragment, declaration, failure)
        raise copy(kept, deep=False) from kept.__cause__

    @classmethod
    def _activation_failure(
        cls,
        catalog: ProviderCatalog,
        fragment: ProviderFragment,
        declaration: EndpointDeclaration,
        error: Exception,
    ) -> MissingFeatureError | ProviderActivationError:
        """The typed error for ``error``, raised by ``declaration``'s factory, chained from it.

        A ``MissingFeatureError`` or ``ProviderActivationError`` the factory raised itself is
        already typed and is returned as it is. A ``ModuleNotFoundError`` for a declared
        top-level import root is an absent optional dependency (``MissingFeatureError``).
        Everything else, an internal import failure, a syntax error or a defect in the factory,
        is a ``ProviderActivationError`` with reason ``activation_failed``."""
        from lionagi._feature_errors import MissingFeatureError
        from lionagi._provider_errors import ProviderActivationError

        if isinstance(error, (MissingFeatureError, ProviderActivationError)):
            return error
        absent = cls._absent_dependency(catalog, fragment, declaration, error)
        if absent is not None:
            return absent
        failure = ProviderActivationError(
            provider=fragment.key,
            endpoint=declaration.key,
            source=catalog.source,
            reason="activation_failed",
        )
        failure.__cause__ = error
        return failure

    @classmethod
    def _absent_dependency(
        cls,
        catalog: ProviderCatalog,
        fragment: ProviderFragment,
        declaration: EndpointDeclaration,
        error: BaseException,
    ) -> MissingFeatureError | None:
        """A ``MissingFeatureError`` for the dependency ``error`` reports absent, or ``None``.

        ``error`` counts only when it is a ``ModuleNotFoundError`` whose ``name`` equals, exactly,
        one of the top-level import roots a requirement of ``declaration`` lists. A module
        missing from inside the provider's own packages, or a submodule of a declared root, is
        a defect and not an absence."""
        from lionagi._feature_errors import MissingFeatureError, _declared_missing_import_root

        if not isinstance(error, ModuleNotFoundError) or error.name is None:
            return None
        for requirement in declaration.requirements:
            root = _declared_missing_import_root(error, requirement.import_roots)
            if root is not None:
                absent = MissingFeatureError(
                    feature=_PROVIDERS_FEATURE,
                    missing_distribution=requirement.distribution,
                    install_hint=requirement.install_hint,
                    provider=fragment.key,
                    endpoint=declaration.key,
                    reason="missing_dependency",
                    source=catalog.source,
                    import_root=root,
                )
                absent.__cause__ = error
                return absent
        return None

    @classmethod
    def _log_activation_failure(
        cls,
        fragment: ProviderFragment,
        declaration: EndpointDeclaration,
        failure: MissingFeatureError | ProviderActivationError,
    ) -> None:
        """Log the first failure of one declaration. The message holds no exception text; the
        original exception is the ``__cause__`` of what selection raises."""
        from lionagi._feature_errors import MissingFeatureError

        if isinstance(failure, MissingFeatureError):
            logger.debug(
                "provider %r endpoint %r is not available: a declared dependency is not installed",
                fragment.key,
                declaration.key,
            )
            return
        logger.warning(
            "provider %r endpoint %r could not be activated (%s); selecting it raises %s",
            fragment.key,
            declaration.key,
            failure.reason,
            type(failure).__name__,
        )

    @classmethod
    def _match_catalog(
        cls, catalog: ProviderCatalog, provider: str, endpoint: str, kwargs: dict[str, Any]
    ) -> Any | None:
        """Build the endpoint ``catalog`` declares for ``provider`` and ``endpoint``: the
        declaration :meth:`ProviderCatalog.endpoint` selects. ``None`` when the catalog
        declares no such provider, or declares several endpoints for it and none matches the
        named one. In 1.x explicit selection propagates the factory's own
        exception type. Each construction gets the current call's options."""
        declaration = catalog.endpoint(provider, endpoint)
        if declaration is None:
            return None
        outcome = cls._factory_result(catalog, catalog.fragment(provider), declaration)
        if isinstance(outcome, Exception):
            try:
                failure = copy(outcome, deep=False)
            except Exception:  # A custom exception may reject copying.
                failure = outcome
            raise failure.with_traceback(None) from outcome.__cause__
        return outcome(None, **kwargs)

    @classmethod
    def _warn_automatic_selection(cls, provider: str, source: str, generic_pair: bool) -> None:
        """Warn that a selection made with no ``provider_catalog`` changes in 2.0.0.

        The warning names the first line on the call stack outside lionagi and pydantic, and
        is not emitted when that line is in lionhub.

        ``source`` is ``"bundled"`` for a selection the bundled provider catalog made and
        ``"registered"`` for one a runtime registration or a provider plugin made.
        ``generic_pair`` says the call passed ``base_url`` with ``openai_compatible=True``,
        which at 2.0.0 builds the generic OpenAI-compatible endpoint instead of the endpoint
        selected here.
        """
        stacklevel = _stacklevel_outside(*_package_prefixes())
        if stacklevel is None:
            return
        if source == "bundled":
            selected = "selected its endpoint from the bundled provider catalog"
            catalog = (
                "provider_catalog=compose_provider_catalog(get_provider_manifest()) "
                "(from lionagi.service.connections and lionhub.providers)"
            )
        else:
            selected = "selected an endpoint registered at runtime or by a provider plugin"
            catalog = "a provider_catalog that declares this provider"
        if generic_pair:
            message = (
                f"iModel(provider={provider!r}) {selected} {_NO_CATALOG_REASON}. In lionagi "
                f"{REMOVAL_RELEASE} this call, which passes base_url= and "
                "openai_compatible=True, builds the generic OpenAI-compatible endpoint "
                f"instead; to keep the provider's own endpoint, pass {catalog}."
            )
        else:
            message = (
                f"iModel(provider={provider!r}) {selected} {_NO_CATALOG_REASON}. lionagi "
                f"{REMOVAL_RELEASE} removes this automatic selection: pass "
                f"{catalog}, or an Endpoint instance for core alone; an OpenAI-compatible "
                "server can also be reached with base_url= and openai_compatible=True."
            )
        warnings.warn(message, DeprecationWarning, stacklevel=stacklevel)

    @classmethod
    def _generic_endpoint(
        cls,
        provider: str,
        endpoint: str,
        openai_compatible: bool,
        kwargs: dict[str, Any],
        catalog: ProviderCatalog | None,
    ) -> Any:
        """Settle a lookup no declared or registered endpoint matched: reject an unrecognized
        ``provider`` or route it to the generic OpenAI-compatible endpoint. A provider is
        recognized when a registered entry claimed it or, with ``catalog`` supplied, when that
        catalog declares it. Without ``catalog``, a recognized provider always reaches the
        generic endpoint. With ``catalog`` supplied, a provider that catalog declares raises
        ``ProviderNotFoundError`` instead, whatever ``openai_compatible`` or ``base_url``
        say: an explicitly supplied catalog is not extended by the generic endpoint."""
        if catalog is None:
            known = cls._is_known_provider(provider)
        else:
            known = catalog.fragment(provider) is not None
            if known:
                raise cls._catalog_endpoint_not_declared_error(provider, endpoint, catalog)
        if not openai_compatible and not known:
            if kwargs.get("base_url"):
                warnings.warn(
                    f"provider {provider!r} is not registered; routing to the "
                    "generic OpenAI-compatible endpoint because base_url= was "
                    f"given. This implicit fallback is removed in lionagi {REMOVAL_RELEASE}; pass "
                    "openai_compatible=True explicitly (e.g. "
                    "match_endpoint(..., openai_compatible=True)) to silence "
                    "this warning.",
                    DeprecationWarning,
                    stacklevel=4,
                )
            elif catalog is None:
                raise cls._provider_not_found_error(provider)
            else:
                raise cls._catalog_not_found_error(provider, catalog)

        from .endpoint import Endpoint, EndpointConfig

        # "chat" is the endpoint key every declared provider maps to its chat-completions path,
        # and iModel's default; the generic endpoint has no declaration to map it, so it is mapped
        # here, and so is an unset endpoint (None or empty). Any other name is the caller's path
        # and is kept.
        config = EndpointConfig(
            provider=provider,
            endpoint="chat/completions" if not endpoint or endpoint == "chat" else endpoint,
            name="openai_compatible_chat",
            auth_type="bearer",
            content_type="application/json",
            method="POST",
            requires_tokens=True,
            openai_compatible=True,
        )
        return Endpoint(config, **kwargs)

    @classmethod
    def _is_known_provider(cls, provider: str) -> bool:
        """Whether ``provider`` (case-insensitive) is a canonical provider
        name or provider-alias that some registered entry already claimed or the
        bundled provider catalog declares -- i.e. whether rejecting it as
        unrecognized would be wrong regardless of which specific endpoint was
        requested for it."""
        name = provider.lower()
        with cls._lock:
            if name in cls._alias_owners:
                # A busy target keeps its claims for collision checks. They cannot
                # authorize implicit generic routing until revalidation finishes.
                if not cls._loading or any(
                    source not in cls._loading for source in cls._alias_sources.get(name, ())
                ):
                    return True
        catalog, _ = cls._bundled_catalog()
        return catalog is not None and catalog.fragment(provider) is not None

    @classmethod
    def _provider_not_found_error(cls, provider: str) -> ProviderNotFoundError:
        known: set[str] = set()
        for entry in cls._entries:
            known.add(entry.meta.provider)
            known.update(entry.meta.provider_aliases)
        catalog, _ = cls._bundled_catalog()
        if catalog is not None:
            for fragment in catalog.providers:
                known.add(fragment.key)
                known.update(fragment.aliases)
        return ProviderNotFoundError(
            f"no endpoint registered for provider {provider!r}; registered "
            f"providers: {', '.join(sorted(known)) or '(none)'}. Pass "
            "openai_compatible=True to route unrecognized providers to the "
            "generic OpenAI-compatible endpoint explicitly."
        )

    @classmethod
    def _catalog_not_found_error(
        cls, provider: str, catalog: ProviderCatalog
    ) -> ProviderNotFoundError:
        declared = ", ".join(fragment.key for fragment in catalog.providers) or "(none)"
        return ProviderNotFoundError(
            f"no endpoint declared for provider {provider!r} by the provider catalog "
            f"{catalog.source!r}, which was supplied explicitly; declared providers: "
            f"{declared}. Pass openai_compatible=True to route unrecognized providers "
            "to the generic OpenAI-compatible endpoint explicitly."
        )

    @classmethod
    def _catalog_endpoint_not_declared_error(
        cls, provider: str, endpoint: str, catalog: ProviderCatalog
    ) -> ProviderNotFoundError:
        declared = ", ".join(
            declaration.key for declaration in catalog.fragment(provider).endpoints
        )
        requested = f"endpoint {endpoint!r}" if endpoint else "a request that names no endpoint"
        return ProviderNotFoundError(
            f"the provider catalog {catalog.source!r}, which was supplied explicitly, declares "
            f"provider {provider!r} but selects none of its endpoints for {requested}; declared "
            f"endpoints: {declared}. An explicitly supplied catalog is not extended by the "
            "generic OpenAI-compatible endpoint, so openai_compatible= and base_url= do not "
            "apply."
        )

    @classmethod
    def _match_registered(cls, provider: str, endpoint: str, kwargs: dict[str, Any]) -> Any | None:
        """Scan currently-registered entries (built-in + any plugin-activated). ``None`` = no match."""
        provider = provider.lower()
        first_for_provider = None
        for entry in tuple(cls._entries):
            m = entry.meta
            if not (provider == m.provider or provider in m.provider_aliases):
                continue
            if not cls._revalidate_plugin_entry(entry):
                continue
            if first_for_provider is None:
                first_for_provider = entry
            if not endpoint or endpoint == m.endpoint or endpoint in m.aliases:
                return entry.cls(None, **kwargs)

        if first_for_provider is not None:
            # Single-endpoint providers (claude_code, codex, pi) always match; non-empty unmatched falls through.
            if not endpoint:
                return first_for_provider.cls(None, **kwargs)
            n = sum(
                1
                for e in tuple(cls._entries)
                if e.meta.provider == provider or provider in e.meta.provider_aliases
                if cls._revalidate_plugin_entry(e)
            )
            if n == 1:
                return first_for_provider.cls(None, **kwargs)

        return None

    @classmethod
    def _revalidate_plugin_entry(cls, entry: _RegistryEntry) -> bool:
        """Keep a plugin entry available only while its declared target remains
        trusted, caching the expensive `PluginRegistry.activate_target()` rescan
        behind a stat+digest fast path. See
        docs/internals/core.md#endpointregistry-plugin-revalidation."""
        if entry.plugin_name is None or entry.plugin_target is None:
            return True

        from lionagi.plugins import PluginActivationError, PluginRegistry

        source = (entry.plugin_name, entry.plugin_target)
        with cls._lock:
            if source in cls._loading or entry not in cls._entries:
                return False

        generation = PluginRegistry.snapshot_generation()
        stat_signature = cls._plugin_entry_stat(*source)
        stat_unchanged = (
            stat_signature is not None
            and entry._validated_generation == generation
            and entry._validated_stat == stat_signature
        )
        if stat_unchanged:
            digest = cls._plugin_entry_digest(*source)
            if digest is not None and entry._validated_digest == digest:
                with cls._lock:
                    return source not in cls._loading and entry in cls._entries

        try:
            with cls._provider_slot(*source) as busy:
                if busy is not None:
                    return False
                with cls._lock:
                    if entry not in cls._entries:
                        return False
                PluginRegistry.activate_target(*source)
                if entry not in cls._entries:
                    # Re-execution installed new classes. The next scan selects them.
                    return False
                entry._validated_generation = generation
                entry._validated_stat = cls._plugin_entry_stat(*source)
                entry._validated_digest = cls._plugin_entry_digest(*source)
                return True
        except PluginActivationError as exc:
            if PluginRegistry._is_provider_contention(exc):
                return False
            with cls._lock:
                if source not in cls._loading and entry in cls._entries:
                    # Evict all siblings of the failed target, never a replacement.
                    cls._remove_entries(
                        [e for e in cls._entries if (e.plugin_name, e.plugin_target) == source]
                    )
            return False

    @classmethod
    def _plugin_entry_stat(cls, plugin_name: str, target: str) -> _PluginStatSignature | None:
        """Cheap ``(mtime_ns, ctime_ns, size, inode)`` first-gate signature for the
        manifest, every declared path, and user settings -- probabilistic, not a
        correctness guarantee (see docs/internals/core.md#endpointregistry-plugin-revalidation).
        ``None`` forces the caller back onto the full ``activate_target()`` path."""
        from lionagi.plugins import PluginRegistry
        from lionagi.plugins._user_settings import user_settings_path
        from lionagi.plugins.discovery import _collect_declared_paths

        record = PluginRegistry.get(plugin_name)
        if record is None or record.manifest is None:
            return None
        declared_paths = set(_collect_declared_paths(record.manifest))
        if target.split(":", 1)[0] not in declared_paths:
            return None
        try:
            manifest_stat = record.manifest_path.stat()
            declared_stats = []
            for relative_path in sorted(declared_paths):
                path_stat = (record.bundle_dir / relative_path).stat()
                declared_stats.append(
                    (
                        relative_path,
                        (
                            path_stat.st_mtime_ns,
                            path_stat.st_ctime_ns,
                            path_stat.st_size,
                            path_stat.st_ino,
                        ),
                    )
                )
        except OSError:
            return None

        try:
            settings_mtime_ns = user_settings_path().stat().st_mtime_ns
        except FileNotFoundError:
            settings_mtime_ns = None
        except OSError:
            return None

        return (
            (
                manifest_stat.st_mtime_ns,
                manifest_stat.st_ctime_ns,
                manifest_stat.st_size,
                manifest_stat.st_ino,
            ),
            tuple(declared_stats),
            settings_mtime_ns,
        )

    @classmethod
    def _plugin_entry_digest(cls, plugin_name: str, target: str) -> _ContentDigest | None:
        """Content hashes for an entry's manifest and every declared path -- the
        correctness guarantee `_plugin_entry_stat`'s cheap signature feeds into.
        ``None`` means the plugin is unknown, the target is undeclared, or a
        covered file could not be read."""
        from lionagi.plugins import PluginRegistry
        from lionagi.plugins.discovery import _collect_declared_paths

        record = PluginRegistry.get(plugin_name)
        if record is None or record.manifest is None:
            return None
        module_path = target.split(":", 1)[0]
        declared_paths = set(_collect_declared_paths(record.manifest))
        if module_path not in declared_paths:
            return None
        try:
            manifest_bytes = record.manifest_path.read_bytes()
            declared_digests = tuple(
                (
                    relative_path,
                    hash_file(record.bundle_dir / relative_path, algorithm=HashAlgorithm.BLAKE2B),
                )
                for relative_path in sorted(declared_paths)
            )
        except OSError:
            return None
        return (
            compute_hash(manifest_bytes, algorithm=HashAlgorithm.BLAKE2B, max_bytes=None),
            declared_digests,
        )

    @classmethod
    @contextmanager
    def _provider_slot(
        cls, plugin_name: str, module: str, digest: str | None = None
    ) -> Iterator[_ProviderLoad | None]:
        """Reserve one target, or yield its current loader. Never wait under the lock."""
        source = (plugin_name, module)
        owner = threading.get_ident()
        claim = None
        with cls._lock:
            busy = cls._loading.get(source)
            if busy is None:
                claim = cls._loading[source] = _ProviderLoad(owner, threading.Event(), digest)
            elif digest is not None and busy.owner == owner and busy.digest is None:
                # A lookup reserves before calling activate_target. Only that call
                # can adopt its reservation, never a recursive call from plugin code.
                busy.digest = digest
                busy = None

        if claim is None:
            yield busy
            return

        try:
            yield None
            claim.published = True
        finally:
            with cls._lock:
                del cls._loading[source]
                claim.done.set()

    @classmethod
    @contextmanager
    def _registering_provider(cls, plugin_name: str, module: str) -> Iterator[None]:
        """Publish a completed module as a unit. The caller owns the target slot."""
        source = (plugin_name, module)
        with cls._lock:
            old = {e for e in cls._entries if (e.plugin_name, e.plugin_target) == source}
            owners = (
                cls._owners_for([e for e in cls._entries if e not in old])
                if old
                else cls._alias_owners.copy()
            )
        pending = _ProviderRegistration(source, [], owners)
        local = cls._plugin_registration
        previous = getattr(local, "active", ())
        local.active = (*previous, pending)
        try:
            yield
        finally:
            if previous:
                local.active = previous
            else:
                del local.active

        if not pending.entries and not old:
            return
        with cls._lock:
            cls._reject_builtin_collisions(plugin_name, module, pending.entries)
            # Keep nested successes. Recheck against the current owners before publishing
            # any row, and keep the target's old position on revalidation.
            entries = [e for e in cls._entries if e not in old]
            position = next((i for i, e in enumerate(cls._entries) if e in old), len(entries))
            sources: _AliasSources = {}
            owners = cls._owners_for(entries, sources)
            for entry in pending.entries:
                cls._claim_provider_identity(owners, entry, sources)
            entries[position:position] = pending.entries
            cls._entries[:] = entries
            cls._alias_owners = owners
            cls._alias_sources = sources

    @classmethod
    def _consult_plugin_providers(cls) -> bool:
        """Import every ACTIVE plugin's declared provider module, lazily, only
        from ``match()`` after a registered-entry miss -- never at import time.
        Skip busy targets, including the current module during a nested lookup.
        Returns whether any import succeeded."""
        try:
            from lionagi.plugins import PluginActivationError, PluginRegistry
        except ImportError:
            return False

        targets = PluginRegistry.active_provider_targets()
        if not targets:
            return False

        imported = False
        for plugin_name, module in targets:
            try:
                with ExitStack() as stack:
                    with cls._lock:
                        if (plugin_name, module) in cls._loading:
                            continue
                        if any(
                            entry.plugin_name == plugin_name and entry.plugin_target == module
                            for entry in cls._entries
                        ):
                            imported = True
                            continue
                        # Check and reserve together, then leave the lock before import.
                        stack.enter_context(cls._provider_slot(plugin_name, module))
                    with cls._registering_provider(plugin_name, module):
                        PluginRegistry.activate_target(plugin_name, module)
                    imported = True
            except (PluginActivationError, ProviderAliasCollisionError) as exc:
                cause = (
                    exc._cause_message(ProviderAliasCollisionError)
                    if isinstance(exc, PluginActivationError)
                    else str(exc)
                )
                if cause is not None:
                    logger.warning(
                        "plugin %r provider module %r rejected: %s", plugin_name, module, cause
                    )
        return imported

    @classmethod
    def _reject_builtin_collisions(
        cls, plugin_name: str, module: str, pending: list[_RegistryEntry] | None = None
    ) -> None:
        """A plugin provider must never silently take over a provider name a
        built-in already serves. Drop (and log) any entry this activation just
        added whose provider name/alias matches an already-registered built-in;
        the built-in stays authoritative. Entries are identified by recorded
        provenance, not by ``__module__`` (a provider module may register a
        class defined in a helper module)."""
        builtin_names: set[str] = set()
        for entry in cls._entries:
            if entry.plugin_name is None:
                builtin_names.add(entry.meta.provider)
                builtin_names.update(entry.meta.provider_aliases)
        if not builtin_names:
            return

        rejected: list[_RegistryEntry] = []
        for entry in cls._entries if pending is None else pending:
            is_this_activation = entry.plugin_name == plugin_name and entry.plugin_target == module
            collides = entry.meta.provider in builtin_names or any(
                alias in builtin_names for alias in entry.meta.provider_aliases
            )
            if is_this_activation and collides:
                logger.warning(
                    "plugin %r provider module %r declares provider %r, which "
                    "a built-in already serves; the built-in wins and this "
                    "plugin entry is rejected (ADR-0088 D6)",
                    plugin_name,
                    module,
                    entry.meta.provider,
                )
                rejected.append(entry)
        if pending is None:
            cls._remove_entries(rejected)
        else:
            for entry in rejected:
                pending.remove(entry)

    @classmethod
    def _ensure_loaded(cls):
        """Import every declared provider implementation, once. Only the methods whose result
        needs every built-in class (``list_providers``, ``failed_providers``) call this; a
        selection through :meth:`match` and :meth:`canonical_provider` activate only what they
        need and never do."""
        if cls._loaded:
            return
        # A concurrent selection may own a factory which itself needs to
        # register something. Resolve the inputs before locking publication.
        catalog, unavailable = cls._bundled_catalog()
        if catalog is not None:
            for provider in catalog.providers:
                for declaration in provider.endpoints:
                    cls._factory_result(catalog, provider, declaration)
        with cls._lock:
            if cls._loaded:
                return
            from lionagi._feature_errors import MissingFeatureError
            from lionagi._provider_errors import ProviderActivationError

            # Only a full listing adds built-ins to the default registry. Imports and
            # individual selections leave it alone. Keep the first failure per provider
            # while allowing healthy siblings to appear in the listing.
            failed: list[_FailedProvider] = []
            if catalog is None:
                logger.warning(
                    "built-in providers were not registered: "
                    "the provider catalog could not load: %s: %s",
                    type(unavailable).__name__,
                    unavailable,
                )
            else:
                for provider in catalog.providers:
                    first_failure = None
                    for declaration in provider.endpoints:
                        try:
                            cls._activate(catalog, provider, declaration, publish=True)
                        except (MissingFeatureError, ProviderActivationError) as error:
                            if first_failure is None:
                                first_failure = error.with_traceback(None)
                    if first_failure is not None:
                        failed.append(
                            _FailedProvider(
                                provider=provider.key,
                                names=(provider.key, *provider.aliases),
                                error=first_failure,
                            )
                        )
            # Test-only scripted provider (provider="scripted"): a leaf core module,
            # always loadable, gated behind LIONAGI_CHAT_PROVIDER=scripted. Imported after
            # the declared providers so it stays last among the registered entries. A lookup
            # no declared provider answered may have registered it earlier; its entries move
            # behind everything else registered since, as a cold load leaves them.
            _import_provider_module(_SCRIPTED_MODULE)
            scripted = [e for e in cls._entries if e.cls.__module__ == _SCRIPTED_MODULE]
            if scripted:
                moved = {id(e) for e in scripted}
                cls._entries[:] = [e for e in cls._entries if id(e) not in moved] + scripted
            cls._failed = tuple(failed)
            cls._loaded = True

    @classmethod
    def canonical_provider(cls, provider: str) -> str:
        """The provider a name or provider-alias resolves to when matched
        ("openai-codex" -> "codex", "claude" -> "claude_code"); a name no entry
        claims comes back folded the same way. The name is folded as the match
        folds it, letter case only, so a padded name comes back padded and names
        no provider, as the match finds none for it. A provider the bundled
        provider catalog declares resolves from its declaration, without importing
        an endpoint implementation; any other name resolves from the registered
        entries' claims."""
        key = provider.lower()
        catalog, _ = cls._bundled_catalog()
        if catalog is not None:
            fragment = catalog.fragment(key)
            if fragment is not None:
                return fragment.key
        return cls._alias_owners.get(key, key)

    @classmethod
    def declared_endpoint_class(
        cls,
        provider: str,
        endpoint: str | None = None,
        *,
        provider_catalog: ProviderCatalog | None = None,
    ) -> type | None:
        """The endpoint class a catalog declares for ``provider`` and ``endpoint``, or ``None``.

        ``provider_catalog`` is read when it is supplied and the bundled catalog otherwise;
        ``provider`` and ``endpoint`` are matched as :meth:`ProviderCatalog.endpoint` matches
        them. Only the selected declaration's implementation is imported. ``None`` when the
        catalog cannot load, declares no such endpoint, or the declaration cannot activate: that
        failure stays in this composition for a later selection to raise.
        """
        from lionagi._feature_errors import MissingFeatureError
        from lionagi._provider_errors import ProviderActivationError

        catalog = provider_catalog if provider_catalog is not None else cls._bundled_catalog()[0]
        if catalog is None:
            return None
        fragment = catalog.fragment(provider)
        declaration = catalog.endpoint(provider, endpoint) if fragment is not None else None
        if declaration is None:
            return None
        try:
            if provider_catalog is not None:
                outcome = cls._factory_result(catalog, fragment, declaration)
                return None if isinstance(outcome, Exception) else outcome
            return cls._activate(catalog, fragment, declaration)
        except (MissingFeatureError, ProviderActivationError):
            return None

    @classmethod
    def list_providers(cls) -> list[dict[str, Any]]:
        """One row per registered endpoint, after every declared provider has been imported.

        The rows of the endpoints the bundled catalog declares come first, in the catalog's
        order whichever providers were selected before. An entry is a declared endpoint's when
        its class has the module and qualified name of that declaration's ``diagnostic_id``,
        the rule :meth:`_refuse_declared_provider` uses. The rows of every other entry follow
        in the order they registered in, with the test-only scripted provider's behind the
        entries registered before the load. Without a bundled catalog every row keeps its
        registration order."""
        cls._ensure_loaded()
        entries = list(cls._entries)
        catalog, _ = cls._bundled_catalog()
        if catalog is not None:
            position = {
                declaration.diagnostic_id: index
                for index, declaration in enumerate(
                    d for fragment in catalog.providers for d in fragment.endpoints
                )
            }

            def implementation(entry: _RegistryEntry) -> str:
                return f"{entry.cls.__module__}:{entry.cls.__qualname__}"

            entries = sorted(
                (e for e in entries if implementation(e) in position),
                key=lambda e: position[implementation(e)],
            ) + [e for e in entries if implementation(e) not in position]
        return [
            {
                "provider": e.meta.provider,
                "endpoint": e.meta.endpoint,
                "aliases": list(e.meta.aliases),
                "type": e.meta.endpoint_type.value,
                "class": e.cls.__name__,
                "options": e.meta.options.__name__ if e.meta.options else None,
            }
            for e in entries
        ]

    @classmethod
    def failed_providers(cls) -> list[dict[str, Any]]:
        """One row per provider the bundled provider catalog declares whose activation failed
        when the registry loaded, in catalog order whichever providers were selected before;
        empty when none failed. Each row has the ``provider`` key, the ``endpoint`` key the
        failure was raised for (or ``None``), the ``source`` of the declaration and the
        ``reason``. The failure is the error a selection of that endpoint raises, a
        ``ProviderActivationError`` or a ``MissingFeatureError``, and a row carries no
        exception text."""
        cls._ensure_loaded()
        return [
            {
                "provider": failed.provider,
                "endpoint": failed.error.endpoint,
                "source": failed.error.source,
                "reason": failed.error.reason,
            }
            for failed in cls._failed
        ]


def register_endpoint(
    provider: str,
    endpoint: str,
    aliases: list[str] | None = None,
    endpoint_type: EndpointType = EndpointType.API,
    provider_aliases: list[str] | None = None,
    options: type[BaseModel] | None = None,
    base_url: str | None = None,
    auth_type: str | None = None,
    content_type: str | None = None,
    api_key_env: str | None = None,
):
    """Decorator that registers an endpoint and injects ``_ENDPOINT_META``."""
    return EndpointRegistry.register(
        provider=provider,
        endpoint=endpoint,
        aliases=aliases,
        endpoint_type=endpoint_type,
        provider_aliases=provider_aliases,
        options=options,
        base_url=base_url,
        auth_type=auth_type,
        content_type=content_type,
        api_key_env=api_key_env,
    )


# Declared, not inferred: the optional third-party dependency each module
# imported through ``_import_provider_module`` needs, keyed by dotted module
# path. A module with no entry here has none; add one the day such a module
# imports its optional dependency at module scope (none does today).
_PROVIDER_OPTIONAL_DEPENDENCIES: dict[str, tuple[str, ...]] = {}


def _import_provider_module(mod: str) -> None:
    """Preflight-check ``mod``'s declared optional dependencies, then import.
    A missing dependency skips the import entirely (debug log, module body
    never runs); once dependencies resolve, any ``ImportError`` is
    unconditionally a provider-load failure (warning)."""
    missing = [
        dep for dep in _PROVIDER_OPTIONAL_DEPENDENCIES.get(mod, ()) if not is_import_installed(dep)
    ]
    if missing:
        logger.debug(
            "provider module %r not registered: optional dependency %r is not installed",
            mod,
            missing[0],
        )
        return
    try:
        import_module(mod)
    except ImportError as e:
        logger.warning(
            "provider module %r failed to import and was not registered: %s",
            mod,
            e,
        )


def _package_prefixes() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The directory prefixes of the loaded packages in ``_UNNAMED_PACKAGES``: those a
    selection warning looks past, then those at which it stays silent.

    A package that is not loaded has no frame on the stack, so it adds no prefix.
    """
    looked_past: list[str] = []
    silent: list[str] = []
    for name in _UNNAMED_PACKAGES:
        for path in getattr(sys.modules.get(name), "__path__", ()):
            (silent if name in _SILENT_PACKAGES else looked_past).append(os.path.join(path, ""))
    return tuple(looked_past), tuple(silent)


def _stacklevel_outside(looked_past: tuple[str, ...], silent: tuple[str, ...] = ()) -> int | None:
    """The ``stacklevel`` at which the caller's ``warnings.warn`` names the innermost frame
    whose file lies outside ``looked_past``, the caller itself being level 1, or ``None``
    when that frame's file lies in ``silent``.

    When every frame lies inside ``looked_past``, it is the level of the outermost frame, so
    the warning is still emitted. Frames of the import machinery are not counted, because
    ``warnings.warn`` skips them when it counts.
    """
    frame = sys._getframe(1)
    level = 1
    while not frame.f_code.co_filename.startswith(silent):
        if not frame.f_code.co_filename.startswith(looked_past):
            return level
        parent = frame.f_back
        while parent is not None and (
            "importlib" in parent.f_code.co_filename and "_bootstrap" in parent.f_code.co_filename
        ):
            parent = parent.f_back
        if parent is None:
            return level
        frame = parent
        level += 1
    return None


def _warn_automatic_context_window(model_name: str) -> None:
    """Warn that a context window read from the bundled provider catalog, with no
    ``provider_catalog`` given, is not read that way in 2.0.0.

    The warning is named and silenced as the automatic selection warning is: it names the
    first line on the call stack outside lionagi and pydantic, and is not emitted when that
    line is in lionhub.
    """
    stacklevel = _stacklevel_outside(*_package_prefixes())
    if stacklevel is None:
        return
    message = (
        f"The context window of {model_name!r} was read from the bundled provider catalog "
        f"{_NO_CATALOG_REASON}. lionagi {REMOVAL_RELEASE} removes this automatic lookup: set "
        "context_window on the endpoint's config, or pass "
        "provider_catalog=compose_provider_catalog(get_provider_manifest()) "
        "(from lionagi.service.connections and lionhub.providers) to the lookup or to an "
        "iModel built from a provider name."
    )
    warnings.warn(message, DeprecationWarning, stacklevel=stacklevel)
