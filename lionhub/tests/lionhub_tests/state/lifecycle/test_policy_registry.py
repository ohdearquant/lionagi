# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""PolicyRegistry self-validation and the built-in
policies' structural integrity."""

from __future__ import annotations

import copy
import dataclasses
import pickle

import pytest

from lionhub.state.lifecycle import DEFAULT_REGISTRY, EdgePolicy, LifecyclePolicy
from lionhub.state.lifecycle.policy import ImmutableEdgeMap, PolicyRegistry, build_default_registry


def _policy(**overrides) -> LifecyclePolicy:
    base = dict(
        entity_type="widget",
        table="widgets",
        statuses=frozenset({"open", "closed"}),
        initial_statuses=frozenset({"open"}),
        terminal_statuses=frozenset({"closed"}),
        edges={},
        same_status="append",
        patch_fields=frozenset(),
        reason_prefixes=frozenset(),
    )
    base.update(overrides)
    return LifecyclePolicy(**base)


def test_default_build_order_and_policy_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    registered = []
    register = PolicyRegistry.register

    def record(registry: PolicyRegistry, policy: LifecyclePolicy) -> None:
        register(registry, policy)
        registered.append(policy.entity_type)

    with monkeypatch.context() as patch:
        patch.setattr(PolicyRegistry, "register", record)
        first = build_default_registry()
    assert registered == [
        "session",
        "invocation",
        "show",
        "play",
        "team",
        "schedule_run",
        "dispatch",
        "schedule",
    ]
    second = build_default_registry()
    assert first is not second and first is not DEFAULT_REGISTRY and second is not DEFAULT_REGISTRY
    for registry in first, second:
        assert registry.entity_types() == DEFAULT_REGISTRY.entity_types()
        with pytest.raises(RuntimeError, match="registry is sealed"):
            registry.register(_policy())
    for name in registered:
        a, b, default = (registry.get(name) for registry in (first, second, DEFAULT_REGISTRY))
        assert a == b == default
        assert a is not b and a is not default and b is not default
        for registry in first, second, DEFAULT_REGISTRY:
            policy = registry.get(name)
            assert policy is registry.get(name)
            assert isinstance(policy.edges, ImmutableEdgeMap)
            assert tuple(policy.edges.items()) == tuple(default.edges.items())


def test_registry_views_survive_repeated_seal_and_copies() -> None:
    registry = PolicyRegistry()
    other = PolicyRegistry()
    source = _policy(edges={"open": (EdgePolicy("closed"),)})
    registry.register(source)
    stored = registry.get("widget")
    assert stored == source and stored is not source
    registry.register(_policy(entity_type="alpha", table="alphas"))
    assert other.entity_types() == frozenset()
    other.register(_policy())
    assert other.get("widget") != stored
    for _ in range(2):
        registry.seal()
        assert registry.get("widget") is stored
        with pytest.raises(ValueError) as exc:
            registry.get("unknown")
        assert str(exc.value) == (
            "lifecycle policy: unknown entity_type 'unknown'; registered types are ['alpha', 'widget']"
        )
        with pytest.raises(RuntimeError, match="registry is sealed"):
            registry.register(_policy(entity_type="late", table="late_widgets"))

    shallow = copy.copy(registry)
    assert shallow is not registry and shallow.get("widget") is stored
    for restored in copy.deepcopy(registry), pickle.loads(pickle.dumps(registry)):
        assert restored is not registry
        assert restored.entity_types() == registry.entity_types()
        for key in registry.entity_types():
            policy = restored.get(key)
            assert policy == registry.get(key) and policy is not registry.get(key)
            assert policy is restored.get(key)
            assert isinstance(policy.edges, ImmutableEdgeMap)
            assert policy.edges is not registry.get(key).edges
        with pytest.raises(RuntimeError, match="registry is sealed"):
            restored.register(_policy(entity_type="late", table="late_widgets"))


def _rejected(
    registry: PolicyRegistry,
    policy: LifecyclePolicy,
    message: str,
    error: type[Exception] = ValueError,
) -> None:
    before = registry.entity_types()
    with pytest.raises(error) as exc:
        registry.register(policy)
    assert type(exc.value) is error
    assert str(exc.value) == "lifecycle policy registration: " + message
    assert registry.entity_types() == before


def test_first_invalid_declaration_field_and_recovery() -> None:
    # Start with overlapping faults, then fix just the first remaining one each time.
    invalid = frozenset({"z", "a"})
    edge = EdgePolicy("missing", required_patch_fields=invalid, required_guard_fields=invalid)
    policy = _policy(
        initial_statuses=invalid, terminal_statuses=invalid, edges={"unknown": (edge,)}
    )
    registry = PolicyRegistry()
    registry.register(_policy())
    sealed = PolicyRegistry()
    sealed.register(_policy())
    sealed.seal()
    _rejected(
        sealed, policy, "registry is sealed; cannot register entity_type 'widget'", RuntimeError
    )
    _rejected(registry, policy, "entity_type 'widget' is already registered")
    policy = dataclasses.replace(policy, entity_type="item")
    _rejected(registry, policy, "table 'widgets' is already registered (for entity_type 'widget')")
    policy = dataclasses.replace(policy, table="items")
    prefix = "entity_type 'item' "
    _rejected(registry, policy, prefix + "declares initial_statuses outside statuses: ['a', 'z']")
    policy = dataclasses.replace(policy, initial_statuses=frozenset({"open"}))
    _rejected(registry, policy, prefix + "declares terminal_statuses outside statuses: ['a', 'z']")
    policy = dataclasses.replace(policy, terminal_statuses=frozenset({"closed"}))
    _rejected(registry, policy, prefix + "declares edges from unknown status 'unknown'")
    policy = dataclasses.replace(policy, edges={"open": (edge,)})
    _rejected(registry, policy, prefix + "edge 'open' -> 'missing' targets an unknown status")
    edge = dataclasses.replace(edge, to_status="closed")
    for kind in "patch", "guard":
        policy = dataclasses.replace(policy, edges={"open": (edge,)})
        _rejected(
            registry,
            policy,
            prefix + f"edge 'open' -> 'closed' requires {kind} field(s) ['a', 'z'] "
            "outside the policy's patch_fields allowlist",
        )
        edge = dataclasses.replace(edge, required_patch_fields=frozenset())
    valid = dataclasses.replace(policy, patch_fields=invalid)
    registry.register(valid)
    assert registry.get("item") == valid
    assert registry.get("widget") == _policy()


class _Key(str):
    pass


@pytest.mark.parametrize(
    "key", ["", "  ", " padded ", _Key("custom")], ids=["empty", "spaces", "padded", "subclass"]
)
def test_custom_registry_preserves_string_keys(key: str) -> None:
    registry = PolicyRegistry()
    registry.register(_policy(entity_type=key, table=key))
    registry.seal()
    [name] = registry.entity_types()
    assert name == key and type(name) is type(key)
    policy = registry.get(str(key))
    assert policy.entity_type == policy.table == key
    assert type(policy.entity_type) is type(key) and type(policy.table) is type(key)
    assert _Key(key) in registry and registry.get(_Key(key)) is policy
    assert _Key("missing") not in registry
    with pytest.raises(ValueError) as exc:
        registry.get(_Key("missing"))
    assert type(exc.value) is ValueError
    assert str(exc.value) == (
        f"lifecycle policy: unknown entity_type 'missing'; registered types are {[key]}"
    )

    other = PolicyRegistry()
    other.register(policy)
    _rejected(
        other,
        _policy(entity_type=_Key(key), table="another"),
        f"entity_type {key!r} is already registered",
    )
    _rejected(
        other,
        _policy(entity_type="another", table=str(key)),
        f"table {key!r} is already registered (for entity_type {key!r})",
    )
    other.register(_policy(entity_type="another", table="another"))
    assert other.get(str(key)) == policy


def test_default_registry_has_the_eight_built_in_entity_types() -> None:
    assert DEFAULT_REGISTRY.entity_types() == frozenset(
        {"session", "invocation", "show", "play", "team", "schedule_run", "dispatch", "schedule"}
    )


@pytest.mark.parametrize(
    "entity_type",
    ["session", "invocation", "show", "play", "team", "schedule_run", "dispatch", "schedule"],
)
def test_default_registry_policy_is_internally_consistent(entity_type: str) -> None:
    policy = DEFAULT_REGISTRY.get(entity_type)
    assert policy.initial_statuses <= policy.statuses
    assert policy.terminal_statuses <= policy.statuses
    for from_status, edges in policy.edges.items():
        assert from_status in policy.statuses
        for edge in edges:
            assert edge.to_status in policy.statuses
            assert edge.required_patch_fields <= policy.patch_fields
            assert edge.required_guard_fields <= policy.patch_fields


@pytest.mark.parametrize(
    "entity_type",
    ["session", "invocation", "show", "play", "team", "schedule_run", "dispatch", "schedule"],
)
def test_default_registry_required_guard_fields_within_patch_fields_allowlist(
    entity_type: str,
) -> None:
    """Built-in-consistency check: every edge's required_guard_fields must be
    a subset of the owning policy's patch_fields allowlist."""
    policy = DEFAULT_REGISTRY.get(entity_type)
    for edges in policy.edges.values():
        for edge in edges:
            assert edge.required_guard_fields <= policy.patch_fields


def test_get_unknown_entity_type_raises_with_registered_types_listed() -> None:
    with pytest.raises(ValueError, match="unknown entity_type"):
        DEFAULT_REGISTRY.get("bogus")


def test_register_duplicate_entity_type_rejected() -> None:
    registry = PolicyRegistry()
    registry.register(_policy())
    with pytest.raises(ValueError, match="already registered"):
        registry.register(_policy(table="other_widgets"))


def test_register_duplicate_table_rejected() -> None:
    registry = PolicyRegistry()
    registry.register(_policy())
    with pytest.raises(ValueError, match="table .* is already registered"):
        registry.register(_policy(entity_type="other_widget"))


def test_register_initial_status_outside_statuses_rejected() -> None:
    registry = PolicyRegistry()
    with pytest.raises(ValueError, match="initial_statuses outside statuses"):
        registry.register(_policy(initial_statuses=frozenset({"nonexistent"})))


def test_register_terminal_status_outside_statuses_rejected() -> None:
    registry = PolicyRegistry()
    with pytest.raises(ValueError, match="terminal_statuses outside statuses"):
        registry.register(_policy(terminal_statuses=frozenset({"nonexistent"})))


def test_register_edge_from_unknown_status_rejected() -> None:
    registry = PolicyRegistry()
    with pytest.raises(ValueError, match="edges from unknown status"):
        registry.register(_policy(edges={"nonexistent": (EdgePolicy(to_status="closed"),)}))


def test_register_edge_to_unknown_status_rejected() -> None:
    registry = PolicyRegistry()
    with pytest.raises(ValueError, match="targets an unknown status"):
        registry.register(_policy(edges={"open": (EdgePolicy(to_status="nonexistent"),)}))


def test_register_edge_required_patch_field_outside_allowlist_rejected() -> None:
    registry = PolicyRegistry()
    with pytest.raises(ValueError, match="outside the policy's patch_fields allowlist"):
        registry.register(
            _policy(
                edges={
                    "open": (
                        EdgePolicy(to_status="closed", required_patch_fields=frozenset({"nope"})),
                    )
                },
                patch_fields=frozenset({"reason"}),
            )
        )


def test_register_edge_required_guard_field_outside_allowlist_rejected() -> None:
    registry = PolicyRegistry()
    with pytest.raises(ValueError, match="outside the policy's patch_fields allowlist"):
        registry.register(
            _policy(
                edges={
                    "open": (
                        EdgePolicy(
                            to_status="closed",
                            required_guard_fields=frozenset({"not_a_column"}),
                        ),
                    )
                },
                patch_fields=frozenset({"reason"}),
            )
        )


def test_get_returns_a_registered_policy() -> None:
    registry = PolicyRegistry()
    policy = _policy()
    registry.register(policy)
    # Not `is policy` — register() wraps the edge map in an immutable view,
    # which for a frozen dataclass means storing a new instance, not the
    # caller's original object. Field-for-field equality still holds.
    stored = registry.get("widget")
    assert stored == policy
    assert stored.entity_type == "widget"


def test_contains() -> None:
    registry = PolicyRegistry()
    registry.register(_policy())
    assert "widget" in registry
    assert "bogus" not in registry


# Registry/policy immutability


def test_registered_policy_edge_map_mutation_raises() -> None:
    """A caller holding a policy from get() must not be able to mutate the
    edge map in place and change global transition behavior for the process."""
    registry = PolicyRegistry()
    registry.register(_policy(edges={"open": (EdgePolicy(to_status="closed"),)}))
    policy = registry.get("widget")
    with pytest.raises(TypeError):
        policy.edges["open"] = ()


def test_default_registry_edge_map_mutation_raises() -> None:
    policy = DEFAULT_REGISTRY.get("dispatch")
    with pytest.raises(TypeError):
        policy.edges["delivering"] = ()


def test_default_registry_is_sealed_late_registration_raises() -> None:
    with pytest.raises(RuntimeError, match="registry is sealed"):
        DEFAULT_REGISTRY.register(_policy(entity_type="late_widget", table="late_widgets"))


def test_locally_constructed_registry_accepts_registration_before_sealing() -> None:
    registry = PolicyRegistry()
    registry.register(_policy())  # does not raise — unsealed by default
    assert "widget" in registry
    registry.seal()
    with pytest.raises(RuntimeError, match="registry is sealed"):
        registry.register(_policy(entity_type="other_widget", table="other_widgets"))


# ImmutableEdgeMap: immutable but serialization-safe


def test_immutable_edge_map_item_assignment_raises() -> None:
    edge_map = ImmutableEdgeMap({"open": (EdgePolicy(to_status="closed"),)})
    with pytest.raises(TypeError):
        edge_map["open"] = ()


def test_immutable_edge_map_has_no_mutator_surface() -> None:
    edge_map = ImmutableEdgeMap({"open": (EdgePolicy(to_status="closed"),)})
    with pytest.raises(TypeError):
        del edge_map["open"]
    for mutator in ("update", "clear", "pop", "popitem", "setdefault"):
        assert not hasattr(edge_map, mutator)


def test_immutable_edge_map_inherited_dict_paths_cannot_mutate() -> None:
    """The mutation paths a dict subclass cannot close must all fail here:
    the in-place union operator, re-invoking __init__, reaching for dict's
    C-level mutators directly, and attribute reassignment — and the map's
    contents must be unchanged after every attempt."""
    edge_map = ImmutableEdgeMap({"open": (EdgePolicy(to_status="closed"),)})
    before = dict(edge_map)
    with pytest.raises(TypeError):
        edge_map |= {"new": ()}
    with pytest.raises(TypeError):
        edge_map.__init__({"new": ()})
    with pytest.raises(TypeError):
        dict.__setitem__(edge_map, "new", ())
    with pytest.raises(TypeError):
        edge_map._edges = {}
    with pytest.raises(TypeError):
        edge_map._edges["new"] = ()
    assert dict(edge_map) == before


def test_registered_policy_edges_cannot_be_mutated_via_inherited_paths() -> None:
    registry = PolicyRegistry()
    registry.register(_policy(edges={"open": (EdgePolicy(to_status="closed"),)}))
    edges = registry.get("widget").edges
    before = dict(edges)
    with pytest.raises(TypeError):
        registry.get("widget").edges["new"] = ()
    with pytest.raises(TypeError):
        edges.__init__({"new": ()})
    with pytest.raises(TypeError):
        edges._edges["new"] = ()
    assert dict(registry.get("widget").edges) == before


def test_registered_policy_dataclasses_replace_works() -> None:
    registry = PolicyRegistry()
    registry.register(_policy(edges={"open": (EdgePolicy(to_status="closed"),)}))
    policy = registry.get("widget")
    replaced = dataclasses.replace(policy, entity_type="widget2")
    assert replaced.entity_type == "widget2"
    assert replaced.edges == policy.edges


def test_registered_policy_dataclasses_asdict_works() -> None:
    """asdict() must not raise on a registered policy. A non-dict Mapping is
    deep-copied by asdict rather than recursed into, so the edges value stays
    an ImmutableEdgeMap holding EdgePolicy instances — and the copy is
    independent of the registered original."""
    registry = PolicyRegistry()
    registry.register(_policy(edges={"open": (EdgePolicy(to_status="closed"),)}))
    policy = registry.get("widget")
    as_dict = dataclasses.asdict(policy)
    assert isinstance(as_dict, dict)
    assert isinstance(as_dict["edges"], ImmutableEdgeMap)
    assert as_dict["edges"]["open"] == (EdgePolicy(to_status="closed"),)
    assert as_dict["edges"] is not policy.edges


def test_registered_policy_pickle_round_trips() -> None:
    registry = PolicyRegistry()
    registry.register(_policy(edges={"open": (EdgePolicy(to_status="closed"),)}))
    policy = registry.get("widget")
    restored = pickle.loads(pickle.dumps(policy))
    assert restored == policy
    assert isinstance(restored.edges, ImmutableEdgeMap)
    with pytest.raises(TypeError):
        restored.edges["open"] = ()
    with pytest.raises(TypeError):
        restored.edges._edges["open"] = ()
    copied = copy.deepcopy(policy)
    with pytest.raises(TypeError):
        copied.edges._edges["open"] = ()
