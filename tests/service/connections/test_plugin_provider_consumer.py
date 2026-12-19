# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for the plugin-provider consumer wiring in ``EndpointRegistry.match``.

On a provider-resolution miss, an active (trusted + enabled + still-trusted)
plugin's declared provider modules are imported and the match is re-run once
before falling back to the generic OpenAI-compatible endpoint (ADR-0088 D3).
A plugin that is untrusted, disabled, or whose declared files changed since
trust was recorded contributes nothing, and the fallback stays byte-for-byte
identical to today's behavior.
"""

from __future__ import annotations

import os
import pathlib
import sys
import threading
from types import SimpleNamespace

import pytest

from lionagi.plugins._user_settings import (
    read_user_settings,
    user_settings_path,
    write_user_settings,
)
from lionagi.plugins.discovery import discover_plugins
from lionagi.plugins.registry import PluginActivationError, PluginRegistry, PluginState
from lionagi.plugins.trust import trust_plugin
from lionagi.service.connections.match_endpoint import match_endpoint
from lionagi.service.connections.registry import EndpointRegistry, ProviderNotFoundError

MANIFEST = """\
name: {name}
version: "0.1.0"
lionagi: ">=0.0,<100.0"

capabilities:
  providers:
    - module: providers/endpoint.py
"""

PROVIDER_MODULE = """\
from lionagi.service.connections.registry import register_endpoint
from lionagi.service.connections.endpoint import Endpoint


@register_endpoint(provider="{provider}", endpoint="chat")
class PluginProviderEndpoint(Endpoint):
    pass
"""


def _clear_plugin_modules() -> None:
    """Drop every ``sys.modules`` entry left by ``PluginRegistry.activate_target``.

    ``PluginRegistry.reset()`` (already run around every test by the repo-wide
    ``_reset_plugin_registry`` autouse fixture) only clears the registry's own
    scan/activation caches -- the actual module object it installed into
    ``sys.modules`` stays there for the life of the worker process. Without
    this, a module imported by one test would still satisfy
    ``key in sys.modules`` in a later test in the same xdist worker even
    though that later test's plugin was never consulted, which is exactly
    the false-positive this file's "was it actually imported" assertions
    guard against.
    """
    for key in [k for k in sys.modules if k.startswith("_lionagi_plugin_")]:
        del sys.modules[key]


@pytest.fixture(autouse=True)
def _isolate_endpoint_registry():
    """Snapshot/restore ``EndpointRegistry``'s class-level entries around each test.

    A plugin provider module self-registers via ``@register_endpoint`` as a
    process-lifetime side effect of import, same as any built-in provider
    module -- without this, one test's plugin-registered entry would leak
    into every later test in this file (and, if xdist schedules another
    provider-routing test into the same worker, into that file too).
    """
    EndpointRegistry._ensure_loaded()
    saved_entries = list(EndpointRegistry._entries)
    saved_owners = EndpointRegistry._alias_owners.copy()
    saved_sources = {
        key: sources.copy() for key, sources in EndpointRegistry._alias_sources.items()
    }
    saved_loaded = EndpointRegistry._loaded
    _clear_plugin_modules()
    yield
    EndpointRegistry._entries = saved_entries
    EndpointRegistry._alias_owners = saved_owners
    EndpointRegistry._alias_sources = saved_sources
    EndpointRegistry._loaded = saved_loaded
    _clear_plugin_modules()


def _trust(dir_name: str) -> None:
    d = next(x for x in discover_plugins() if x.dir_name == dir_name)
    trust_plugin(d)


def _module_key(plugin_name: str) -> str:
    """The exact ``sys.modules`` key ``PluginRegistry.activate_target`` uses for the
    provider module declared in this test file's manifests, so tests can assert
    it either was or was not actually imported (the real side-effect signal)."""
    return f"_lionagi_plugin_{plugin_name}__providers_endpoint.py"


def _write_provider_plugin(
    write_plugin,
    dir_name: str,
    *,
    name: str | None = None,
    provider: str = "acme-llm",
    trust: bool = True,
):
    plugin_name = name or dir_name
    bundle = write_plugin(
        dir_name,
        MANIFEST.format(name=plugin_name),
        files={"providers/endpoint.py": PROVIDER_MODULE.format(provider=provider)},
    )
    if trust:
        _trust(dir_name)
    return bundle


def test_repeated_plugin_alias_collision_keeps_its_diagnostic(write_plugin, caplog):
    from lionagi.service.connections.endpoint import Endpoint
    from lionagi.service.connections.registry import register_endpoint

    @register_endpoint(provider="local-owner", endpoint="chat", provider_aliases=["local-alias"])
    class LocalEndpoint(Endpoint):
        pass

    source = PROVIDER_MODULE.replace(
        'provider="{provider}", endpoint="chat"',
        'provider="local-plugin", endpoint="chat", provider_aliases=["local-alias"]',
    )
    write_plugin(
        "conflicting-names",
        MANIFEST.format(name="conflicting-names"),
        files={"providers/endpoint.py": source},
    )
    _trust("conflicting-names")
    for _ in range(2):
        caplog.clear()
        with pytest.raises(ProviderNotFoundError):
            match_endpoint("unregistered-probe", "chat")
        assert any(
            "conflicting-names" in r.message and "local-alias" in r.message for r in caplog.records
        )
        assert type(match_endpoint("local-owner", "chat")) is LocalEndpoint


@pytest.mark.parametrize("conflict", [False, True], ids=["module-error", "alias-conflict"])
@pytest.mark.parametrize("check", ["listing", "ownership", "reuse"])
@pytest.mark.parametrize("direct", [False, True], ids=["miss", "direct"])
def test_failed_provider_module_publishes_nothing(write_plugin, caplog, conflict, check, direct):
    """A loader failure must not publish a prefix of the failed module. Looking up a
    failed endpoint first would let revalidation remove the very entry under test."""
    from lionagi.service.connections.endpoint import Endpoint
    from lionagi.service.connections.registry import register_endpoint

    @register_endpoint(
        provider="retained-owner", endpoint="chat", provider_aliases=["retained-alias"]
    )
    class Retained(Endpoint):
        pass

    source = """\
import warnings
from lionagi.service.connections.endpoint import Endpoint
from lionagi.service.connections.registry import register_endpoint


@register_endpoint(provider="failed-first", endpoint="chat", provider_aliases=["first-alias"])
class First(Endpoint):
    pass


@register_endpoint(provider="failed-second", endpoint="chat", provider_aliases=["second-alias"])
class Second(Endpoint):
    pass


warnings.warn("reached the end of the two registrations", UserWarning)
"""
    if conflict:
        source += """\
@register_endpoint(provider="third", endpoint="chat", provider_aliases=["retained-alias"])
class Third(Endpoint):
    pass
"""
    else:
        source += 'raise RuntimeError("module initialization failed")\n'
    write_plugin(
        "fails-late",
        MANIFEST.format(name="fails-late"),
        files={"providers/endpoint.py": source},
    )
    _trust("fails-late")
    original = EndpointRegistry.list_providers()
    with pytest.warns(UserWarning, match="end of the two registrations"):
        if direct:
            with pytest.raises(PluginActivationError):
                PluginRegistry.activate_target("fails-late", "providers/endpoint.py")
        else:
            with pytest.raises(ProviderNotFoundError):
                match_endpoint("unrelated-provider", "chat")

    assert EndpointRegistry.canonical_provider("retained-alias") == "retained-owner"
    assert type(match_endpoint("retained-owner", "chat")) is Retained
    if check == "listing":
        assert EndpointRegistry.list_providers() == original
    elif check == "ownership":
        for alias in ("first-alias", "second-alias"):
            assert EndpointRegistry.canonical_provider(alias) == alias
    else:
        # A different provider can claim both aliases and both canonical names.
        @register_endpoint(
            provider="replacement",
            endpoint="chat",
            provider_aliases=["first-alias", "failed-first", "second-alias", "failed-second"],
        )
        class Replacement(Endpoint):
            pass

        assert type(match_endpoint("second-alias", "chat")) is Replacement

    if conflict:
        caplog.clear()
        with pytest.raises(ProviderNotFoundError):
            match_endpoint("another-miss", "chat")
        assert any(
            "fails-late" in r.message and "retained-alias" in r.message for r in caplog.records
        )


def test_failed_outer_provider_keeps_success_of_nested_target(monkeypatch):
    """A nested activation owns its own rows even if both use the same helper module."""
    targets = [("outer", "providers/outer.py")]

    def activate(cls, name, target):
        if name == "inner":
            EndpointRegistry.register(
                provider="nested-owner", endpoint="chat", provider_aliases=["nested-alias"]
            )(type("Inner", (), {}))
            return SimpleNamespace(__name__="inner_module")
        EndpointRegistry.register(
            provider="outer-before", endpoint="chat", provider_aliases=["before-alias"]
        )(type("Before", (), {}))
        targets[:] = [("inner", "providers/inner.py")]
        assert EndpointRegistry._consult_plugin_providers()
        EndpointRegistry.register(
            provider="outer-after", endpoint="chat", provider_aliases=["after-alias"]
        )(type("After", (), {}))
        raise PluginActivationError(name, target, "outer failed")

    monkeypatch.setattr(
        PluginRegistry, "active_provider_targets", classmethod(lambda cls: targets[:])
    )
    monkeypatch.setattr(PluginRegistry, "activate_target", classmethod(activate))
    assert not EndpointRegistry._consult_plugin_providers()
    assert EndpointRegistry.canonical_provider("nested-alias") == "nested-owner"
    assert EndpointRegistry.canonical_provider("before-alias") == "before-alias"
    assert EndpointRegistry.canonical_provider("after-alias") == "after-alias"
    published = [
        (entry.meta.provider, entry.plugin_name, entry.plugin_target)
        for entry in EndpointRegistry._entries
        if entry.meta.provider in {"outer-before", "outer-after", "nested-owner"}
    ]
    assert published == [("nested-owner", "inner", "providers/inner.py")]


def test_interrupted_provider_discards_its_declarations_and_propagates(monkeypatch):
    class Interrupted(BaseException):
        pass

    def activate(cls, name, target):
        EndpointRegistry.register(
            provider="interrupted", endpoint="chat", provider_aliases=["unfinished"]
        )(type("InterruptedEndpoint", (), {}))
        raise Interrupted

    monkeypatch.setattr(
        PluginRegistry,
        "active_provider_targets",
        classmethod(lambda cls: [("interrupted", "providers/endpoint.py")]),
    )
    monkeypatch.setattr(PluginRegistry, "activate_target", classmethod(activate))
    before = EndpointRegistry.list_providers()
    with pytest.raises(Interrupted):
        EndpointRegistry._consult_plugin_providers()
    assert EndpointRegistry.list_providers() == before
    assert EndpointRegistry.canonical_provider("unfinished") == "unfinished"


@pytest.mark.parametrize("succeed", [False, True])
def test_provider_prefix_is_invisible_during_activation(monkeypatch, succeed):
    """A callback reading the registry before activation ends sees no partial module."""
    during = []
    original = EndpointRegistry.list_providers()

    def activate(cls, name, target):
        EndpointRegistry.register(
            provider="not-ready", endpoint="chat", provider_aliases=["pending-alias"]
        )(type("Pending", (), {}))
        during.append(
            (
                EndpointRegistry.canonical_provider("pending-alias"),
                EndpointRegistry.list_providers(),
            )
        )
        if not succeed:
            raise PluginActivationError(name, target, "initialization failed")
        return SimpleNamespace(__name__="finished_module")

    monkeypatch.setattr(
        PluginRegistry,
        "active_provider_targets",
        classmethod(lambda cls: [("activation", "providers/endpoint.py")]),
    )
    monkeypatch.setattr(PluginRegistry, "activate_target", classmethod(activate))
    assert EndpointRegistry._consult_plugin_providers() is succeed
    assert during == [("pending-alias", original)]
    if succeed:
        assert EndpointRegistry.canonical_provider("pending-alias") == "not-ready"
        assert [r["provider"] for r in EndpointRegistry.list_providers()].count("not-ready") == 1
    else:
        assert EndpointRegistry.canonical_provider("pending-alias") == "pending-alias"
        assert EndpointRegistry.list_providers() == original


def test_direct_provider_activation_keeps_ownership_through_cached_hits(write_plugin):
    bundle = _write_provider_plugin(write_plugin, "direct-only", provider="direct-owned")
    module = PluginRegistry.activate_target("direct-only", "providers/endpoint.py")
    assert PluginRegistry.activate_target("direct-only", "providers/endpoint.py") is module
    selected = match_endpoint("direct-owned", "chat")
    assert type(selected) is module.PluginProviderEndpoint
    rows = [r for r in EndpointRegistry.list_providers() if r["provider"] == "direct-owned"]
    assert len(rows) == 1

    path = bundle / "providers" / "endpoint.py"
    path.write_text(path.read_text() + "\n# changed since approval\n")
    with pytest.raises(ProviderNotFoundError):
        match_endpoint("direct-owned", "chat")


@pytest.mark.parametrize("fails", [False, True], ids=["success", "failure"])
def test_revalidation_after_reset_replaces_or_withdraws_the_whole_target(
    write_plugin, monkeypatch, fails
):
    """Re-execution must not register the same rows as unowned endpoints."""
    monkeypatch.delenv("TEST_PROVIDER_FAIL_ON_RELOAD", raising=False)
    source = """\
import os
from lionagi.service.connections.endpoint import Endpoint
from lionagi.service.connections.registry import register_endpoint


@register_endpoint(provider="reload-one", endpoint="chat", provider_aliases=["reload-alias"])
class Primary(Endpoint):
    pass


@register_endpoint(provider="reload-two", endpoint="chat", provider_aliases=["sibling-alias"])
class Sibling(Endpoint):
    pass


if os.environ.get("TEST_PROVIDER_FAIL_ON_RELOAD"):
    @register_endpoint(provider="reload-extra", endpoint="chat", provider_aliases=["extra-alias"])
    class Extra(Endpoint):
        pass

    raise RuntimeError("provider failed on reload")
"""
    write_plugin(
        "reload-plugin",
        MANIFEST.format(name="reload-plugin"),
        files={"providers/endpoint.py": source},
    )
    _trust("reload-plugin")
    before = EndpointRegistry.list_providers()
    assert match_endpoint("reload-one", "chat").config.provider == "reload-one"
    active = EndpointRegistry.list_providers()
    assert [row["provider"] for row in active[len(before) :]] == ["reload-one", "reload-two"]
    PluginRegistry.reset()
    if fails:
        monkeypatch.setenv("TEST_PROVIDER_FAIL_ON_RELOAD", "1")
        with pytest.raises(ProviderNotFoundError):
            match_endpoint("reload-one", "chat")
        assert EndpointRegistry.list_providers() == before
        for alias in ("reload-alias", "sibling-alias", "extra-alias"):
            assert EndpointRegistry.canonical_provider(alias) == alias
    else:
        selected = match_endpoint("reload-one", "chat")
        current = PluginRegistry.activate_target("reload-plugin", "providers/endpoint.py")
        assert type(selected) is current.Primary
        assert type(match_endpoint("sibling-alias", "chat")) is current.Sibling
        assert EndpointRegistry.list_providers() == active


def test_nested_alias_claim_is_rechecked_before_outer_publication(monkeypatch):
    targets = [("outer-owner", "providers/outer.py")]

    def activate(cls, name, target):
        EndpointRegistry.register(
            provider=name, endpoint="chat", provider_aliases=["shared-claim"]
        )(type("Registered", (), {}))
        if name == "outer-owner":
            targets[:] = [("inner-owner", "providers/inner.py")]
            assert EndpointRegistry._consult_plugin_providers()
        return SimpleNamespace(__name__=name)

    monkeypatch.setattr(
        PluginRegistry, "active_provider_targets", classmethod(lambda cls: targets[:])
    )
    monkeypatch.setattr(PluginRegistry, "activate_target", classmethod(activate))
    assert not EndpointRegistry._consult_plugin_providers()
    assert EndpointRegistry.canonical_provider("shared-claim") == "inner-owner"
    assert [
        row["provider"]
        for row in EndpointRegistry.list_providers()
        if row["provider"] in {"inner-owner", "outer-owner"}
    ] == ["inner-owner"]


class TestPluginProviderHit:
    def test_active_plugin_supplies_the_missing_provider(self, write_plugin):
        _write_provider_plugin(write_plugin, "wr", name="web-research", provider="acme-llm")

        result = match_endpoint(provider="acme-llm", endpoint="chat")

        assert type(result).__name__ == "PluginProviderEndpoint"
        assert result.config.provider == "acme-llm"
        assert _module_key("web-research") in sys.modules

    def test_re_running_the_match_finds_the_now_registered_endpoint(self, write_plugin):
        """The second call (after the plugin module import) must return the concrete
        plugin-registered class, not the generic fallback that a naive one-shot scan
        would have produced before the import fired."""
        _write_provider_plugin(write_plugin, "wr", name="web-research", provider="acme-llm")

        first = match_endpoint(provider="acme-llm", endpoint="chat")
        second = match_endpoint(provider="acme-llm", endpoint="chat")

        assert type(first).__name__ == type(second).__name__ == "PluginProviderEndpoint"

    def test_changed_provider_file_withdraws_an_already_registered_endpoint(self, write_plugin):
        bundle = _write_provider_plugin(
            write_plugin, "wr", name="web-research", provider="acme-llm"
        )

        first = match_endpoint(provider="acme-llm", endpoint="chat")
        (bundle / "providers" / "endpoint.py").write_text(
            PROVIDER_MODULE.format(provider="acme-llm") + "\n# changed after activation\n"
        )

        assert PluginRegistry.active_provider_targets() == []
        second = match_endpoint(provider="acme-llm", endpoint="chat", openai_compatible=True)

        assert type(first).__name__ == "PluginProviderEndpoint"
        assert type(second).__name__ == "Endpoint"
        assert second.config.provider == "acme-llm"


class TestPluginProviderRevalidationCaching:
    """``_revalidate_plugin_entry`` must rescan (via
    ``PluginRegistry.activate_target``) on a genuine miss -- first
    resolution, or after the plugin's files changed -- but reuse that result
    on repeat ``match_endpoint`` hits, not re-run the full plugin-directory
    rescan + hash pass on every call for an endpoint that already activated
    cleanly."""

    def test_repeated_hits_do_not_rescan_after_first_revalidation(self, write_plugin, monkeypatch):
        _write_provider_plugin(write_plugin, "wr", name="web-research", provider="acme-llm")

        call_count = 0
        original_activate_target = PluginRegistry.activate_target.__func__

        def counting_activate_target(cls, plugin_name, target):
            nonlocal call_count
            call_count += 1
            return original_activate_target(cls, plugin_name, target)

        monkeypatch.setattr(
            PluginRegistry, "activate_target", classmethod(counting_activate_target)
        )

        first = match_endpoint(provider="acme-llm", endpoint="chat")
        assert type(first).__name__ == "PluginProviderEndpoint"
        calls_after_first_resolution = call_count
        assert calls_after_first_resolution > 0

        for _ in range(5):
            repeat = match_endpoint(provider="acme-llm", endpoint="chat")
            assert type(repeat).__name__ == "PluginProviderEndpoint"

        assert call_count == calls_after_first_resolution, (
            "repeated match_endpoint() hits against an unchanged plugin "
            "endpoint must reuse the cached revalidation, not re-trigger "
            "PluginRegistry.activate_target's full rescan on every call"
        )

    def test_edited_target_after_a_cached_hit_forces_a_fresh_rescan(
        self, write_plugin, monkeypatch
    ):
        """A cache hit must never outlive an actual on-disk change: editing the
        declared target file after it was already cached as valid must still
        trigger a fresh activate_target() call on the very next match()."""
        bundle = _write_provider_plugin(
            write_plugin, "wr", name="web-research", provider="acme-llm"
        )

        call_count = 0
        original_activate_target = PluginRegistry.activate_target.__func__

        def counting_activate_target(cls, plugin_name, target):
            nonlocal call_count
            call_count += 1
            return original_activate_target(cls, plugin_name, target)

        monkeypatch.setattr(
            PluginRegistry, "activate_target", classmethod(counting_activate_target)
        )

        first = match_endpoint(provider="acme-llm", endpoint="chat")
        assert type(first).__name__ == "PluginProviderEndpoint"
        cached_hit = match_endpoint(provider="acme-llm", endpoint="chat")
        assert type(cached_hit).__name__ == "PluginProviderEndpoint"
        calls_before_edit = call_count

        (bundle / "providers" / "endpoint.py").write_text(
            PROVIDER_MODULE.format(provider="acme-llm") + "\n# changed after activation\n"
        )

        second = match_endpoint(provider="acme-llm", endpoint="chat", openai_compatible=True)

        assert call_count > calls_before_edit
        assert type(second).__name__ == "Endpoint"

    def test_target_edited_then_mtime_restored_forces_a_fresh_rescan(
        self, write_plugin, monkeypatch
    ):
        """mtime alone cannot pin content: editing a target's bytes and then
        restoring its ORIGINAL mtime (e.g. ``os.utime`` after a backup
        restore, or a deliberate attempt to dodge an mtime-only staleness
        check) must not let the fast path keep serving the entry cached as
        valid before the edit. The very next match() must still revalidate
        and observe the edit, exactly as the live-edit case above does."""
        bundle = _write_provider_plugin(
            write_plugin, "wr", name="web-research", provider="acme-llm"
        )
        target_path = bundle / "providers" / "endpoint.py"
        original_stat = target_path.stat()

        call_count = 0
        original_activate_target = PluginRegistry.activate_target.__func__

        def counting_activate_target(cls, plugin_name, target):
            nonlocal call_count
            call_count += 1
            return original_activate_target(cls, plugin_name, target)

        monkeypatch.setattr(
            PluginRegistry, "activate_target", classmethod(counting_activate_target)
        )

        first = match_endpoint(provider="acme-llm", endpoint="chat")
        assert type(first).__name__ == "PluginProviderEndpoint"
        cached_hit = match_endpoint(provider="acme-llm", endpoint="chat")
        assert type(cached_hit).__name__ == "PluginProviderEndpoint"
        calls_before_attack = call_count

        target_path.write_text(
            PROVIDER_MODULE.format(provider="acme-llm") + "\n# changed after activation\n"
        )
        os.utime(target_path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        assert target_path.stat().st_mtime_ns == original_stat.st_mtime_ns, (
            "test setup must actually restore the original mtime"
        )

        second = match_endpoint(provider="acme-llm", endpoint="chat", openai_compatible=True)

        assert call_count > calls_before_attack, (
            "restoring a target file's mtime after editing its content must "
            "still force a fresh activate_target() revalidation on the next "
            "match() -- mtime alone is not a valid content-pinning signal"
        )
        assert type(second).__name__ == "Endpoint", (
            "the stale, edited-but-mtime-restored plugin entry must not be served after the edit"
        )

    def test_equal_length_edit_with_static_ctime_still_forces_a_fresh_rescan(
        self, write_plugin, monkeypatch
    ):
        """Neither mtime nor ctime alone is a portable content-pinning
        signal. mtime can be restored with ``os.utime()``; ctime is not even
        a metadata-change token everywhere -- current CPython documents
        ``st_ctime``/``st_ctime_ns`` as file *creation* time on Windows, so a
        content write or ``os.utime()`` never advances it there. An attacker
        (or a naive backup/restore tool) that performs a same-length
        in-place edit, restores the original mtime, and leaves ctime static
        must still be detected: the fast path must fall back to a content
        digest whenever its stat signature claims nothing changed, not trust
        the stat tuple by itself. This reproduces the Windows/static-ctime
        case on any host by freezing the ctime this test observes back to
        its pre-edit value after performing the edit.
        """
        bundle = _write_provider_plugin(
            write_plugin, "wr", name="web-research", provider="acme-llm"
        )
        target_path = bundle / "providers" / "endpoint.py"
        original_stat = target_path.stat()

        call_count = 0
        original_activate_target = PluginRegistry.activate_target.__func__

        def counting_activate_target(cls, plugin_name, target):
            nonlocal call_count
            call_count += 1
            return original_activate_target(cls, plugin_name, target)

        monkeypatch.setattr(
            PluginRegistry, "activate_target", classmethod(counting_activate_target)
        )

        first = match_endpoint(provider="acme-llm", endpoint="chat")
        assert type(first).__name__ == "PluginProviderEndpoint"
        cached_hit = match_endpoint(provider="acme-llm", endpoint="chat")
        assert type(cached_hit).__name__ == "PluginProviderEndpoint"
        calls_before_attack = call_count

        original_bytes = target_path.read_bytes()
        edited_bytes = original_bytes.replace(b"pass", b"PASS", 1)
        assert edited_bytes != original_bytes
        assert len(edited_bytes) == len(original_bytes), (
            "test setup must keep the edit equal-length so size cannot betray it"
        )
        target_path.write_bytes(edited_bytes)
        os.utime(target_path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        edited_stat = target_path.stat()
        assert edited_stat.st_size == original_stat.st_size, (
            "test setup must actually preserve the original size"
        )
        assert edited_stat.st_mtime_ns == original_stat.st_mtime_ns, (
            "test setup must actually restore the original mtime"
        )
        assert edited_stat.st_ino == original_stat.st_ino, (
            "test setup must actually preserve the original inode"
        )

        # Freeze what this file reports for st_ctime_ns back to its pre-edit
        # value from here on, so this test reproduces the Windows/
        # static-ctime case regardless of what the host filesystem actually
        # does to ctime for an in-place write + os.utime().
        real_stat = pathlib.Path.stat
        frozen_ctime_ns = original_stat.st_ctime_ns

        def frozen_ctime_stat(self, *args, **kwargs):
            result = real_stat(self, *args, **kwargs)
            if self == target_path:
                return SimpleNamespace(
                    st_mtime_ns=result.st_mtime_ns,
                    st_ctime_ns=frozen_ctime_ns,
                    st_size=result.st_size,
                    st_ino=result.st_ino,
                )
            return result

        monkeypatch.setattr(pathlib.Path, "stat", frozen_ctime_stat)

        second = match_endpoint(provider="acme-llm", endpoint="chat", openai_compatible=True)

        assert call_count > calls_before_attack, (
            "a same-length in-place edit whose mtime is restored and whose "
            "ctime never advances (the Windows case) must still force a "
            "fresh activate_target() revalidation on the next match() -- "
            "the fast path must confirm with a content digest whenever "
            "its stat signature alone claims nothing changed"
        )
        assert type(second).__name__ == "Endpoint", (
            "the stale, edited-but-signature-preserved plugin entry must not be served after the edit"
        )

    def test_edited_sibling_declared_file_forces_a_fresh_rescan(self, write_plugin, monkeypatch):
        bundle = write_plugin(
            "wr",
            (
                "name: web-research\n"
                'version: "0.1.0"\n'
                'lionagi: ">=0.0,<100.0"\n\n'
                "capabilities:\n"
                "  providers:\n"
                "    - module: providers/endpoint.py\n"
                "    - module: providers/sibling.py\n"
            ),
            files={
                "providers/endpoint.py": PROVIDER_MODULE.format(provider="acme-llm"),
                "providers/sibling.py": PROVIDER_MODULE.format(provider="acme-sibling"),
            },
        )
        _trust("wr")

        call_count = 0
        original_activate_target = PluginRegistry.activate_target.__func__

        def counting_activate_target(cls, plugin_name, target):
            nonlocal call_count
            call_count += 1
            return original_activate_target(cls, plugin_name, target)

        monkeypatch.setattr(
            PluginRegistry, "activate_target", classmethod(counting_activate_target)
        )

        first = match_endpoint(provider="acme-llm", endpoint="chat")
        cached_hit = match_endpoint(provider="acme-llm", endpoint="chat")
        assert type(first).__name__ == type(cached_hit).__name__ == "PluginProviderEndpoint"
        calls_before_edit = call_count

        (bundle / "providers" / "sibling.py").write_text(
            PROVIDER_MODULE.format(provider="acme-sibling") + "\n# changed after activation\n"
        )

        second = match_endpoint(provider="acme-llm", endpoint="chat", openai_compatible=True)

        assert call_count > calls_before_edit
        assert type(second).__name__ == "Endpoint"

    def test_spoofed_metadata_on_inactive_declared_sibling_forces_rescan(
        self, write_plugin, monkeypatch
    ):
        bundle = write_plugin(
            "wr",
            (
                "name: web-research\n"
                'version: "0.1.0"\n'
                'lionagi: ">=0.0,<100.0"\n\n'
                "capabilities:\n"
                "  agents: [agents/research.md]\n"
                "  providers:\n"
                "    - module: providers/endpoint.py\n"
            ),
            files={
                "agents/research.md": "trusted profile\n",
                "providers/endpoint.py": PROVIDER_MODULE.format(provider="acme-llm"),
            },
        )
        _trust("wr")
        sibling_path = bundle / "agents" / "research.md"
        original_stat = sibling_path.stat()

        call_count = 0
        original_activate_target = PluginRegistry.activate_target.__func__

        def counting_activate_target(cls, plugin_name, target):
            nonlocal call_count
            call_count += 1
            return original_activate_target(cls, plugin_name, target)

        monkeypatch.setattr(
            PluginRegistry, "activate_target", classmethod(counting_activate_target)
        )

        first = match_endpoint(provider="acme-llm", endpoint="chat")
        cached_hit = match_endpoint(provider="acme-llm", endpoint="chat")
        assert type(first).__name__ == type(cached_hit).__name__ == "PluginProviderEndpoint"
        calls_before_attack = call_count

        sibling_path.write_text("changed profile\n")
        os.utime(sibling_path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        edited_stat = sibling_path.stat()
        assert edited_stat.st_size == original_stat.st_size
        assert edited_stat.st_mtime_ns == original_stat.st_mtime_ns
        assert edited_stat.st_ino == original_stat.st_ino

        real_stat = pathlib.Path.stat
        frozen_ctime_ns = original_stat.st_ctime_ns

        def frozen_ctime_stat(self, *args, **kwargs):
            result = real_stat(self, *args, **kwargs)
            if self == sibling_path:
                return SimpleNamespace(
                    st_mtime_ns=result.st_mtime_ns,
                    st_ctime_ns=frozen_ctime_ns,
                    st_size=result.st_size,
                    st_ino=result.st_ino,
                )
            return result

        monkeypatch.setattr(pathlib.Path, "stat", frozen_ctime_stat)

        second = match_endpoint(provider="acme-llm", endpoint="chat", openai_compatible=True)

        assert call_count > calls_before_attack, (
            "an equal-length edit to any declared sibling must force a fresh "
            "activate_target() revalidation even when its stat signature is unchanged"
        )
        assert type(second).__name__ == "Endpoint"

    def test_edited_settings_forces_a_fresh_rescan(self, write_plugin, monkeypatch):
        _write_provider_plugin(write_plugin, "wr", name="web-research", provider="acme-llm")

        call_count = 0
        original_activate_target = PluginRegistry.activate_target.__func__

        def counting_activate_target(cls, plugin_name, target):
            nonlocal call_count
            call_count += 1
            return original_activate_target(cls, plugin_name, target)

        monkeypatch.setattr(
            PluginRegistry, "activate_target", classmethod(counting_activate_target)
        )

        first = match_endpoint(provider="acme-llm", endpoint="chat")
        cached_hit = match_endpoint(provider="acme-llm", endpoint="chat")
        assert type(first).__name__ == type(cached_hit).__name__ == "PluginProviderEndpoint"
        calls_before_edit = call_count

        settings_path = user_settings_path()
        previous_stat = settings_path.stat()
        settings = read_user_settings()
        settings.setdefault("plugins", {})["web-research"] = {"enabled": False}
        write_user_settings(settings)
        if settings_path.stat().st_mtime_ns == previous_stat.st_mtime_ns:
            os.utime(
                settings_path,
                ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns + 1_000_000_000),
            )

        second = match_endpoint(provider="acme-llm", endpoint="chat", openai_compatible=True)

        assert call_count > calls_before_edit
        assert type(second).__name__ == "Endpoint"


@pytest.mark.parametrize("direct", [False, True], ids=["lookup", "direct"])
@pytest.mark.parametrize("operation", ["listing", "same", "unrelated", "consult"])
def test_provider_import_can_join_registry_worker(write_plugin, monkeypatch, direct, operation):
    name = "joining-plugin"
    other = "other-plugin"
    target = "providers/endpoint.py"
    started = threading.Event()
    visits = []
    finished = []
    errors = []
    results = []

    def work():
        started.set()
        try:
            if operation == "listing":
                results.append(EndpointRegistry.list_providers())
            elif operation == "consult":
                results.append(EndpointRegistry._consult_plugin_providers())
            else:
                requested = name if operation == "same" else other
                results.append(PluginRegistry.activate_target(requested, target))
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=work, daemon=True)

    def join_worker(module_name):
        visits.append(module_name)
        if len(visits) != 1:
            return  # Bound a broken loader to a single extra execution.
        if operation == "listing":
            # The fixture warmed the catalog. Exercise the first listing's publication lock.
            monkeypatch.setattr(EndpointRegistry, "_loaded", False)
            monkeypatch.setattr(EndpointRegistry, "_failed", EndpointRegistry._failed)
        worker.start()
        assert started.wait(timeout=5)
        worker.join(timeout=2)
        finished.append(not worker.is_alive())

    monkeypatch.setitem(sys.modules, "_joined_trace", SimpleNamespace(join_worker=join_worker))
    source = PROVIDER_MODULE.format(provider="joining-owned")
    source += "from _joined_trace import join_worker\njoin_worker(__name__)\n"
    write_plugin(name, MANIFEST.format(name=name), files={target: source})
    _trust(name)
    if operation == "unrelated":
        _write_provider_plugin(write_plugin, other, provider="other-owned")
        assert PluginRegistry.active_provider_targets() == [(name, target), (other, target)]

    try:
        if direct:
            PluginRegistry.activate_target(name, target)
        else:
            match_endpoint("joining-owned", "chat")
    finally:
        if worker.ident is not None:
            worker.join(timeout=5)
            assert not worker.is_alive()

    assert finished == [True], "the worker was still blocked when the module had to return"
    assert visits == [_module_key(name)]
    if operation == "same":
        # A completed module cannot be returned to a worker joined by its own import.
        assert not results
        (error,) = errors
        assert isinstance(error, PluginActivationError)
        assert (error.plugin_name, error.target) == (name, target)
    else:
        assert not errors
        (result,) = results
        if operation == "listing":
            assert not any(row["provider"] == "joining-owned" for row in result)
        elif operation == "consult":
            assert result is False
        else:
            assert result is PluginRegistry.activate_target(other, target)
            assert type(match_endpoint("other-owned", "chat")) is result.PluginProviderEndpoint

    module = PluginRegistry.activate_target(name, target)
    assert module is sys.modules[_module_key(name)]
    assert type(match_endpoint("joining-owned", "chat")) is module.PluginProviderEndpoint
    assert sum(row["provider"] == "joining-owned" for row in EndpointRegistry.list_providers()) == 1
    assert visits == [_module_key(name)]


@pytest.mark.parametrize("fail", [False, True], ids=["success", "failure"])
def test_direct_contender_observes_the_holders_outcome(write_plugin, monkeypatch, fail):
    from lionagi.plugins import registry

    name = "contended"
    target = "providers/endpoint.py"
    entered = threading.Event()
    release = threading.Event()
    verified = threading.Event()
    done = threading.Event()
    outcomes = {}
    visits = []

    def pause():
        visits.append(threading.get_ident())
        entered.set()
        if not release.wait(timeout=8):
            raise TimeoutError("test never released the provider")
        if fail:
            raise RuntimeError("holder rejected")

    def activate(key):
        try:
            outcomes[key] = PluginRegistry.activate_target(name, target)
        except BaseException as exc:
            outcomes[key] = exc
        finally:
            if key == "contender":
                done.set()

    holder = threading.Thread(target=activate, args=("holder",), daemon=True)
    contender = threading.Thread(target=activate, args=("contender",), daemon=True)
    read = registry._read_and_verify_target_bytes

    def track_read(**kwargs):
        value = read(**kwargs)
        if threading.current_thread() is contender:
            verified.set()
        return value

    monkeypatch.setattr(registry, "_read_and_verify_target_bytes", track_read)
    monkeypatch.setitem(sys.modules, "_contended_trace", SimpleNamespace(pause=pause))
    source = PROVIDER_MODULE.format(provider="contended-owner")
    source += "from _contended_trace import pause\npause()\n"
    write_plugin(name, MANIFEST.format(name=name), files={target: source})
    _trust(name)
    holder.start()
    try:
        assert entered.wait(timeout=5)
        contender.start()
        assert verified.wait(timeout=5)
        assert not done.wait(timeout=0.1), "contender did not wait for publication"
    finally:
        release.set()
        holder.join(timeout=5)
        if contender.ident is not None:
            contender.join(timeout=5)
    assert not holder.is_alive() and not contender.is_alive()
    assert visits == [holder.ident]
    assert set(outcomes) == {"holder", "contender"}
    if fail:
        for error in outcomes.values():
            assert isinstance(error, PluginActivationError)
            assert (error.plugin_name, error.target) == (name, target)
        assert _module_key(name) not in sys.modules
        assert "contended-owner" not in EndpointRegistry._alias_owners
    else:
        module = outcomes["holder"]
        assert module is outcomes["contender"] is sys.modules[_module_key(name)]
        assert type(match_endpoint("contended-owner", "chat")) is module.PluginProviderEndpoint
        assert (
            sum(r["provider"] == "contended-owner" for r in EndpointRegistry.list_providers()) == 1
        )


def test_interrupted_provider_can_be_activated_again(write_plugin, monkeypatch):
    class Interrupt(BaseException):
        pass

    visits = []

    def attempt():
        visits.append(True)
        if len(visits) == 1:
            raise Interrupt

    name = "interrupted-provider"
    target = "providers/endpoint.py"
    monkeypatch.setitem(sys.modules, "_interrupted_trace", SimpleNamespace(attempt=attempt))
    source = PROVIDER_MODULE.format(provider="interrupted-owner")
    source += "from _interrupted_trace import attempt\nattempt()\n"
    write_plugin(name, MANIFEST.format(name=name), files={target: source})
    _trust(name)
    with pytest.raises(Interrupt):
        PluginRegistry.activate_target(name, target)
    assert _module_key(name) not in sys.modules
    assert "interrupted-owner" not in EndpointRegistry._alias_owners
    module = PluginRegistry.activate_target(name, target)
    assert type(match_endpoint("interrupted-owner", "chat")) is module.PluginProviderEndpoint
    assert len(visits) == 2


def test_late_alias_conflict_discards_the_whole_activating_module(write_plugin, monkeypatch):
    target = "providers/endpoint.py"
    first, second = "late-publisher", "early-publisher"
    entered = threading.Event()
    release = threading.Event()
    outcomes = {}

    def pause():
        entered.set()
        if not release.wait(timeout=8):
            raise TimeoutError("test never released the first module")

    monkeypatch.setitem(sys.modules, "_publish_trace", SimpleNamespace(pause=pause))
    for name in (first, second):
        source = PROVIDER_MODULE.format(provider=f"{name}-prefix")
        source += f"""
@register_endpoint(provider="{name}", endpoint="chat", provider_aliases=["shared-claim"])
class Claim(Endpoint):
    pass
"""
        if name == first:
            source += "from _publish_trace import pause\npause()\n"
        write_plugin(name, MANIFEST.format(name=name), files={target: source})
        _trust(name)

    def activate(name):
        try:
            outcomes[name] = PluginRegistry.activate_target(name, target)
        except BaseException as exc:
            outcomes[name] = exc

    loser = threading.Thread(target=activate, args=(first,), daemon=True)
    winner = threading.Thread(target=activate, args=(second,), daemon=True)
    loser.start()
    try:
        assert entered.wait(timeout=5)
        winner.start()
        winner.join(timeout=3)
        assert not winner.is_alive(), "unrelated module waited for the first to publish"
        assert outcomes[second] is sys.modules[_module_key(second)]
        assert EndpointRegistry.canonical_provider("shared-claim") == second
        assert f"{first}-prefix" not in EndpointRegistry._alias_owners
    finally:
        release.set()
        loser.join(timeout=5)
        if winner.ident is not None:
            winner.join(timeout=5)
    assert not loser.is_alive() and not winner.is_alive()
    error = outcomes[first]
    assert isinstance(error, PluginActivationError)
    assert (error.plugin_name, error.target) == (first, target)
    assert "shared-claim" in str(error)
    assert _module_key(first) not in sys.modules
    assert EndpointRegistry.canonical_provider("shared-claim") == second
    assert type(match_endpoint("shared-claim", "chat")) is outcomes[second].Claim
    assert [
        (e.plugin_name, e.meta.provider)
        for e in EndpointRegistry._entries
        if e.plugin_name in (first, second)
    ] == [(second, f"{second}-prefix"), (second, second)]
    assert first not in EndpointRegistry._alias_owners
    assert f"{first}-prefix" not in EndpointRegistry._alias_owners


def test_busy_revalidation_defers_without_using_or_evicting_the_previous_rows(
    write_plugin, monkeypatch
):
    name = "busy-reload"
    target = "providers/endpoint.py"
    results = []
    errors = []
    visits = []
    joined = []

    def owned():
        return tuple(e for e in EndpointRegistry._entries if e.plugin_name == name)

    def lookup():
        try:
            for provider in ("busy-owner", "busy-alias"):
                with pytest.raises(ProviderNotFoundError):
                    match_endpoint(provider, "chat")
                generic = match_endpoint(provider, "chat", openai_compatible=True)
                assert type(generic).__name__ == "Endpoint"
                assert generic.config.provider == provider
                assert owned() == previous
            results.append(owned())
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=lookup, daemon=True)

    def on_import():
        visits.append(True)
        if len(visits) == 2:
            worker.start()
            worker.join(timeout=2)
            joined.append(not worker.is_alive())

    monkeypatch.setitem(sys.modules, "_reload_trace", SimpleNamespace(on_import=on_import))
    source = PROVIDER_MODULE.format(provider="busy-owner")
    source += """
@register_endpoint(provider="busy-sibling", endpoint="chat", provider_aliases=["busy-alias"])
class Sibling(Endpoint):
    pass

from _reload_trace import on_import
on_import()
"""
    write_plugin(name, MANIFEST.format(name=name), files={target: source})
    _trust(name)
    old = match_endpoint("busy-owner", "chat")
    previous = owned()
    assert len(previous) == 2
    PluginRegistry.reset()
    try:
        replacement = match_endpoint("busy-owner", "chat")
    finally:
        if worker.ident is not None:
            worker.join(timeout=5)
            assert not worker.is_alive()
    assert joined == [True]
    assert errors == []
    assert results == [previous]
    assert len(visits) == 2
    current = PluginRegistry.activate_target(name, target)
    assert type(replacement) is current.PluginProviderEndpoint
    assert type(replacement) is not type(old)
    assert type(match_endpoint("busy-alias", "chat")) is current.Sibling
    assert len(owned()) == 2


class TestPluginProviderConsultConcurrency:
    def test_activation_can_issue_nested_unmatched_lookup(self, monkeypatch):
        nested_results = []
        thread_results = []
        errors: list[BaseException] = []
        activation_calls = 0

        monkeypatch.setattr(
            PluginRegistry,
            "active_provider_targets",
            classmethod(lambda cls: [("plugin-outer", "providers/outer.py")]),
        )

        def activate_target(cls, plugin_name, module):
            nonlocal activation_calls
            activation_calls += 1
            module_name = "_registry_nested_plugin"
            if activation_calls == 1:
                nested_results.append(
                    match_endpoint(
                        provider="nested-missing", endpoint="chat", openai_compatible=True
                    )
                )
                endpoint_cls = type("PluginProviderEndpoint", (), {"__module__": module_name})
                EndpointRegistry.register(provider="outer-provider", endpoint="chat")(endpoint_cls)
            return SimpleNamespace(__name__=module_name)

        monkeypatch.setattr(PluginRegistry, "activate_target", classmethod(activate_target))

        def consult():
            try:
                thread_results.append(EndpointRegistry._consult_plugin_providers())
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=consult, daemon=True)
        thread.start()
        thread.join(timeout=0.75)

        assert not thread.is_alive(), (
            "provider activation deadlocked while a nested unmatched lookup "
            "re-entered plugin consultation"
        )
        assert errors == []
        assert thread_results == [True]
        assert activation_calls == 1
        assert len(nested_results) == 1
        assert nested_results[0].config.provider == "nested-missing"

    def test_consultations_can_overlap_before_publication(self, monkeypatch):
        first_inside_activation = threading.Event()
        release_first = threading.Event()
        second_attempting_consult = threading.Event()
        second_inside_activation = threading.Event()
        errors: list[BaseException] = []
        targets = {
            "registry-first": ("plugin-first", "providers/first.py", "thread-first-provider"),
            "registry-second": (
                "plugin-second",
                "providers/second.py",
                "thread-second-provider",
            ),
        }

        def active_provider_targets(cls):
            plugin_name, module, _ = targets[threading.current_thread().name]
            return [(plugin_name, module)]

        def activate_target(cls, plugin_name, module):
            _, _, provider = targets[threading.current_thread().name]
            module_name = f"_registry_concurrency_{plugin_name}"
            endpoint_cls = type("PluginProviderEndpoint", (), {"__module__": module_name})
            EndpointRegistry.register(provider=provider, endpoint="chat")(endpoint_cls)
            if threading.current_thread().name == "registry-first":
                first_inside_activation.set()
                if not release_first.wait(timeout=8):
                    raise TimeoutError("timed out waiting to finish the first activation")
            else:
                second_inside_activation.set()
            return SimpleNamespace(__name__=module_name)

        monkeypatch.setattr(
            PluginRegistry, "active_provider_targets", classmethod(active_provider_targets)
        )
        monkeypatch.setattr(PluginRegistry, "activate_target", classmethod(activate_target))

        def consult(*, mark_attempt: bool = False):
            try:
                if mark_attempt:
                    second_attempting_consult.set()
                EndpointRegistry._consult_plugin_providers()
            except BaseException as exc:
                errors.append(exc)

        first = threading.Thread(target=consult, name="registry-first", daemon=True)
        second = threading.Thread(
            target=consult,
            kwargs={"mark_attempt": True},
            name="registry-second",
            daemon=True,
        )
        first.start()
        assert first_inside_activation.wait(timeout=5)
        second.start()
        assert second_attempting_consult.wait(timeout=5)
        try:
            assert second_inside_activation.wait(timeout=3), (
                "a second consultation could not stage its own registration"
            )
            assert "thread-first-provider" not in EndpointRegistry._alias_owners
            assert all(
                entry.meta.provider != "thread-first-provider"
                for entry in EndpointRegistry._entries
            )
        finally:
            release_first.set()
            first.join(timeout=5)
            second.join(timeout=5)

        assert not first.is_alive()
        assert not second.is_alive()
        assert errors == []
        registered = {entry.meta.provider for entry in EndpointRegistry._entries}
        assert {"thread-first-provider", "thread-second-provider"} <= registered


class TestPluginProviderMiss:
    def test_genuinely_unknown_provider_falls_back_identically(self, write_plugin):
        # An active plugin exists but declares an unrelated provider -- a miss
        # for a provider no plugin declares must produce the same fallback
        # shape as when no plugin is installed at all.
        _write_provider_plugin(write_plugin, "wr", name="web-research", provider="acme-llm")

        result = match_endpoint(provider="totally-unknown", endpoint="chat", openai_compatible=True)

        assert type(result).__name__ == "Endpoint"
        assert result.config.provider == "totally-unknown"
        assert result.config.endpoint == "chat/completions"
        assert result.config.auth_type == "bearer"
        assert result.config.content_type == "application/json"

    def test_genuinely_unknown_provider_raises_identically_with_no_opt_in(self, write_plugin):
        # Same setup as above, but without opting into the generic fallback:
        # plugin consultation happening must not change the terminal
        # behavior for a provider nothing declares -- it raises either way.
        _write_provider_plugin(write_plugin, "wr", name="web-research", provider="acme-llm")

        with pytest.raises(ProviderNotFoundError, match="totally-unknown"):
            match_endpoint(provider="totally-unknown", endpoint="chat")

    def test_no_plugins_installed_falls_back_identically(self, write_plugin):
        # `write_plugin` only gives us the isolated HOME; write nothing.
        result = match_endpoint(provider="totally-unknown", endpoint="", openai_compatible=True)

        assert type(result).__name__ == "Endpoint"
        assert result.config.provider == "totally-unknown"
        assert result.config.endpoint == "chat/completions"
        assert result.config.auth_type == "bearer"
        assert result.config.content_type == "application/json"


class TestPluginProviderExclusion:
    def test_untrusted_plugin_is_not_consulted(self, write_plugin):
        _write_provider_plugin(
            write_plugin, "wr", name="web-research", provider="acme-llm", trust=False
        )

        result = match_endpoint(provider="acme-llm", endpoint="chat", openai_compatible=True)

        assert type(result).__name__ == "Endpoint"
        assert result.config.provider == "acme-llm"
        assert _module_key("web-research") not in sys.modules

    def test_disabled_plugin_is_not_consulted(self, write_plugin):
        _write_provider_plugin(write_plugin, "wr", name="web-research", provider="acme-llm")
        settings = read_user_settings()
        settings.setdefault("plugins", {})["web-research"] = {"enabled": False}
        write_user_settings(settings)
        PluginRegistry.reset()

        result = match_endpoint(provider="acme-llm", endpoint="chat", openai_compatible=True)

        assert type(result).__name__ == "Endpoint"
        assert _module_key("web-research") not in sys.modules

    def test_changed_plugin_is_not_consulted(self, write_plugin):
        # Edit the declared provider file *after* trust was recorded but
        # before anything ever asked the registry about this plugin -- the
        # content-pinned hash mismatch reverts it to `changed` at discovery.
        bundle = _write_provider_plugin(
            write_plugin, "wr", name="web-research", provider="acme-llm"
        )
        (bundle / "providers" / "endpoint.py").write_text(
            PROVIDER_MODULE.format(provider="acme-llm") + "\n# tampered after trust\n"
        )

        result = match_endpoint(provider="acme-llm", endpoint="chat", openai_compatible=True)

        assert type(result).__name__ == "Endpoint"
        assert _module_key("web-research") not in sys.modules

    def test_incompatible_version_range_is_not_consulted(self, write_plugin):
        bundle = write_plugin(
            "wr",
            (
                'name: web-research\nversion: "0.1.0"\nlionagi: ">=999.0"\n\n'
                "capabilities:\n  providers:\n    - module: providers/endpoint.py\n"
            ),
            files={"providers/endpoint.py": PROVIDER_MODULE.format(provider="acme-llm")},
        )
        _trust("wr")

        result = match_endpoint(provider="acme-llm", endpoint="chat", openai_compatible=True)

        assert type(result).__name__ == "Endpoint"
        assert _module_key("web-research") not in sys.modules


class TestPluginProviderStaleSnapshotRegression:
    def test_manifest_target_replacement_resolves_without_a_registry_reset(self, write_plugin):
        """``PluginRegistry._snapshot`` is process-cached; a plugin can be edited to
        declare a *different* provider module and re-trusted without anyone calling
        ``PluginRegistry.reset()``. The old target's own failure (no longer declared)
        must not poison resolution of the new one -- enumeration has to come from the
        same fresh rescan as the trust check, not the stale cached manifest."""
        bundle = _write_provider_plugin(
            write_plugin, "wr", name="web-research", provider="acme-old"
        )

        # Freeze the process-cached snapshot (state=ACTIVE, manifest declaring
        # providers/endpoint.py) via an unrelated call, before anything changes.
        assert PluginRegistry.get("web-research").state is PluginState.ACTIVE

        (bundle / "providers" / "endpoint_b.py").write_text(
            PROVIDER_MODULE.format(provider="acme-new")
        )
        (bundle / "plugin.yaml").write_text(
            MANIFEST.format(name="web-research").replace(
                "providers/endpoint.py", "providers/endpoint_b.py"
            )
        )
        _trust("wr")

        # The stale, no-longer-declared target fails on its own merits...
        with pytest.raises(PluginActivationError, match="not declared"):
            PluginRegistry.activate_target("web-research", "providers/endpoint.py")

        # ...but that failure must not block resolution of the provider the
        # manifest actually declares now, with no PluginRegistry.reset() in between.
        result = match_endpoint(provider="acme-new", endpoint="chat")

        assert type(result).__name__ == "PluginProviderEndpoint"
        assert result.config.provider == "acme-new"


class TestBuiltinProviderRestoration:
    def test_builtin_endpoint_remains_registered_after_plugin_provider_tests(self):
        from lionhub.providers.openai.chat import OpenaiChatEndpoint

        result = match_endpoint(provider="openai", endpoint="chat")

        assert isinstance(result, OpenaiChatEndpoint)


class TestPluginProviderBuiltinCollision:
    """ADR-0088 D6: a plugin provider must never silently shadow an
    already-registered built-in. ``EndpointRegistry._reject_builtin_collisions``
    drops the colliding plugin entry and logs a named diagnostic instead."""

    def test_builtin_wins_when_a_plugin_declares_the_same_provider(self, write_plugin, caplog):
        import logging

        from lionhub.providers.openai.chat import OpenaiChatEndpoint

        # "openai" collides with a built-in; the plugin also declares an
        # unrelated provider so a genuine miss (below) triggers import of
        # both -- mirroring how a real plugin's provider module gets
        # imported regardless of which specific provider is being resolved.
        _write_provider_plugin(write_plugin, "wr", name="web-research", provider="openai")

        with caplog.at_level(logging.WARNING, logger="lionagi.service.connections.registry"):
            # A miss on an unrelated provider is what drives `match()` to
            # consult (and thus import) every active plugin provider target,
            # including the one that collides with "openai". The provider
            # itself is still genuinely unregistered, so this raises -- the
            # collision-rejection side effect (asserted below) already ran
            # by the time it does.
            with pytest.raises(ProviderNotFoundError, match="totally-unrelated"):
                match_endpoint(provider="totally-unrelated", endpoint="chat")

        assert "web-research" in caplog.text
        assert "openai" in caplog.text

        result = match_endpoint(provider="openai", endpoint="chat")
        assert isinstance(result, OpenaiChatEndpoint)

    @pytest.mark.parametrize("order", ["colliding-middle", "colliding-first"])
    def test_a_refused_class_leaves_the_rest_of_its_provider_module_registered(
        self, write_plugin, caplog, order
    ):
        """A provider module that registers a class under a built-in provider name keeps
        running: the endpoints it registers before and after that class stay registered,
        the refused class is skipped, and one warning names the plugin and the name."""
        import logging

        from lionhub.providers.openai.chat import OpenaiChatEndpoint

        classes = [
            ("FirstEndpoint", "acme-one"),
            ("CollidingEndpoint", "openai"),
            ("LastEndpoint", "acme-two"),
        ]
        if order == "colliding-first":
            classes = [classes[1], classes[0], classes[2]]
        source = (
            "from lionagi.service.connections.registry import register_endpoint\n"
            "from lionagi.service.connections.endpoint import Endpoint\n"
        ) + "".join(
            f'\n\n@register_endpoint(provider="{provider}", endpoint="chat")\n'
            f"class {name}(Endpoint):\n    pass\n"
            for name, provider in classes
        )
        write_plugin(
            "wr",
            MANIFEST.format(name="web-research"),
            files={"providers/endpoint.py": source},
        )
        _trust("wr")

        with caplog.at_level(logging.WARNING, logger="lionagi.service.connections.registry"):
            with pytest.raises(ProviderNotFoundError, match="totally-unrelated"):
                match_endpoint(provider="totally-unrelated", endpoint="chat")

        for provider, name in (("acme-one", "FirstEndpoint"), ("acme-two", "LastEndpoint")):
            result = match_endpoint(provider=provider, endpoint="chat")
            assert type(result).__name__ == name
            assert type(result).__module__ == _module_key("web-research")
        assert isinstance(match_endpoint(provider="openai", endpoint="chat"), OpenaiChatEndpoint)

        module = sys.modules[_module_key("web-research")]
        assert "_ENDPOINT_META" not in vars(module.CollidingEndpoint)
        assert not [e for e in EndpointRegistry._entries if e.cls is module.CollidingEndpoint]
        warnings_about_the_plugin = [
            record.getMessage()
            for record in caplog.records
            if record.name == "lionagi.service.connections.registry"
            and "web-research" in record.getMessage()
        ]
        assert len(warnings_about_the_plugin) == 1
        assert "providers/endpoint.py" in warnings_about_the_plugin[0]
        assert "'openai'" in warnings_about_the_plugin[0]

    def test_sibling_noncolliding_provider_in_the_same_manifest_still_resolves(self, write_plugin):
        """A collision on one declared provider must not take down a sibling,
        non-colliding provider declared by the same plugin manifest."""
        write_plugin(
            "wr",
            (
                "name: web-research\n"
                'version: "0.1.0"\n'
                'lionagi: ">=0.0,<100.0"\n\n'
                "capabilities:\n"
                "  providers:\n"
                "    - module: providers/colliding.py\n"
                "    - module: providers/ok.py\n"
            ),
            files={
                "providers/colliding.py": PROVIDER_MODULE.format(provider="openai"),
                "providers/ok.py": PROVIDER_MODULE.format(provider="acme-llm"),
            },
        )
        _trust("wr")

        result = match_endpoint(provider="acme-llm", endpoint="chat")

        assert type(result).__name__ == "PluginProviderEndpoint"
        assert result.config.provider == "acme-llm"


@pytest.mark.parametrize("direct", [False, True], ids=["lookup", "direct"])
def test_lookup_before_first_registration_does_not_reenter_the_same_module(
    write_plugin, monkeypatch, direct
):
    # Share the trace across executions even if the loader replaces sys.modules[__name__].
    visits = []
    monkeypatch.setitem(sys.modules, "_early_lookup_trace", SimpleNamespace(visits=visits))
    source = """\
from _early_lookup_trace import visits
from lionagi.service.connections.registry import EndpointRegistry, ProviderNotFoundError

visits.append(__name__)
if len(visits) == 1:  # Bound a regression to one extra execution.
    try:
        EndpointRegistry.match("unknown-during-activation", "chat")
    except ProviderNotFoundError:
        missed = True
    else:
        raise AssertionError("unexpected provider")
"""
    source += PROVIDER_MODULE.format(provider="early-owned")
    name = "early-lookup"
    target = "providers/endpoint.py"
    write_plugin(name, MANIFEST.format(name=name), files={target: source})
    _trust(name)

    if direct:
        PluginRegistry.activate_target(name, target)
    else:
        match_endpoint("early-owned", "chat")
    assert visits == [_module_key(name)]
    module = PluginRegistry.activate_target(name, target)
    assert module.missed is True
    assert sys.modules[_module_key(name)] is module
    assert type(match_endpoint("early-owned", "chat")) is module.PluginProviderEndpoint
    assert visits == [_module_key(name)]
    assert sum(r["provider"] == "early-owned" for r in EndpointRegistry.list_providers()) == 1


def test_verified_target_names_the_bytes_used_for_activation(write_plugin):
    from dataclasses import FrozenInstanceError

    from lionagi.ln import compute_hash

    name, target = "verified-fields", "providers/endpoint.py"
    bundle = _write_provider_plugin(write_plugin, name)
    verified = PluginRegistry._verified_target(name, target)
    assert verified.plugin.dir_name == name
    assert verified.module_path == target and verified.attr is None
    assert verified.source_bytes == (bundle / target).read_bytes()
    assert verified.source_hash == compute_hash(verified.source_bytes, max_bytes=None)
    with pytest.raises(FrozenInstanceError):
        verified.source_hash = "changed"


@pytest.fixture
def shared_provider():
    """Two targets share one canonical name and only one of their aliases."""

    class Registry(EndpointRegistry):
        _entries = []
        _loading = {}
        _alias_owners = {}
        _alias_sources = {}

        @classmethod
        def _bundled_catalog(cls):
            return None, None

    def publish(source, *aliases):
        with Registry._provider_slot(*source), Registry._registering_provider(*source):
            Registry.register("joint", source[0], provider_aliases=list(aliases))(
                type("Shared", (), {})
            )

    left = ("left", "a.py")
    right = ("right", "b.py")
    publish(left, "both", "left-only")
    publish(right, "both", "right-only")
    return Registry, publish, left, right


def test_visibility_during_activation_never_traverses_other_endpoints(shared_provider, monkeypatch):
    registry, _, left, right = shared_provider
    registry.register("direct", "chat", provider_aliases=["local"])(type("Local", (), {}))

    class NoScan(list):
        def __iter__(self):
            raise AssertionError("scanned the endpoint list")

        def __getitem__(self, index):
            raise AssertionError("indexed the endpoint list")

    monkeypatch.setattr(registry, "_entries", NoScan(registry._entries))
    known = registry._is_known_provider
    with registry._provider_slot(*left):
        assert not known("LEFT-only")
        assert known("Joint") and known("both") and known("right-only")
        assert known("LOCAL")
        with registry._provider_slot(*right):
            assert not known("joint") and not known("both")
            assert not known("right-only")
            assert known("local")
            catalog = SimpleNamespace(fragment=lambda name: object() if name == "both" else None)
            with monkeypatch.context() as scoped:
                scoped.setattr(
                    registry, "_bundled_catalog", classmethod(lambda cls: (catalog, None))
                )
                assert known("both") and not known("joint")
        assert known("both") and not known("left-only")
    assert known("left-only")


def test_visibility_follows_published_aliases_through_reload_and_removal(shared_provider):
    registry, publish, left, right = shared_provider
    known = registry._is_known_provider
    with pytest.raises(RuntimeError, match="unpublished"):
        with registry._provider_slot(*left), registry._registering_provider(*left):
            registry.register("joint", "new", provider_aliases=["new"])(type("Pending", (), {}))
            assert not known("new") and not known("left-only")
            raise RuntimeError("unpublished")
    assert known("left-only") and not known("new")
    publish(left, "new")
    with registry._provider_slot(*right):
        assert known("joint") and known("new")
        assert not known("left-only") and not known("both")
        with registry._lock:
            registry._remove_entries([e for e in registry._entries if e.plugin_name == left[0]])
        assert not known("joint") and not known("new")
    assert known("joint") and known("both") and not known("new")


@pytest.mark.parametrize("failure", ["contention", "activation"])
@pytest.mark.parametrize("after_release", ["idle", "reloading", "replaced"])
def test_failed_revalidation_releases_waiters_and_respects_new_owner(
    shared_provider, monkeypatch, failure, after_release
):
    from contextlib import ExitStack, contextmanager

    from lionagi.plugins.registry import _ProviderContentionError

    registry, _, left, right = shared_provider
    reserve = registry._provider_slot
    seen = []

    def install():
        with reserve(*left) as busy, registry._registering_provider(*left):
            assert busy is None
            registry.register("joint", "left", provider_aliases=["both", "left-only"])(
                type("Left", (), {})
            )
            registry.register("sibling", "chat", provider_aliases=["peer"])(type("Sibling", (), {}))

    install()
    original, sibling, other = registry._entries
    error = _ProviderContentionError if failure == "contention" else PluginActivationError

    def fail(cls, *source):
        assert source == left
        with reserve(*left) as waiter:
            assert waiter is registry._loading[left]
            assert not waiter.done.is_set()
            seen.append(waiter)
        raise error(*left, "test failure")

    @contextmanager
    def release(cls, *source):
        try:
            with reserve(*source) as busy:
                yield busy
        finally:
            # Place a second load between release and the exception handler.
            if after_release == "reloading":
                assert pending.enter_context(reserve(*left)) is None
            elif after_release == "replaced":
                install()
                replacements.extend(registry._entries[:2])

    replacements = []
    monkeypatch.setattr(registry, "_plugin_entry_stat", classmethod(lambda cls, *args: None))
    monkeypatch.setattr(registry, "_provider_slot", classmethod(release))
    monkeypatch.setattr(PluginRegistry, "activate_target", classmethod(fail))
    with ExitStack() as pending:
        assert registry._revalidate_plugin_entry(original) is False
        (claim,) = seen
        assert claim.done.is_set() and not claim.published
        if after_release == "reloading":
            assert registry._loading[left] is not claim
            assert not registry._loading[left].done.is_set()
        else:
            assert not registry._loading

    assert not registry._loading
    evicted = failure == "activation" and after_release == "idle"
    expected = [] if evicted else [original, sibling]
    if after_release == "replaced":
        assert len(replacements) == 2
        assert replacements[0] is not original and replacements[1] is not sibling
        expected = replacements
    assert all(a is b for a, b in zip(registry._entries, [*expected, other], strict=True))
    both = {right} if evicted else {left, right}
    sources = {"joint": both, "both": both, "right-only": {right}}
    owners = dict.fromkeys(sources, "joint")
    if not evicted:
        sources.update({"left-only": {left}, "sibling": {left}, "peer": {left}})
        owners.update({"left-only": "joint", "sibling": "sibling", "peer": "sibling"})
    assert registry._alias_sources == sources
    assert registry._alias_owners == owners
