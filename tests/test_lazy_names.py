"""The names a package loads when they are first asked for, and what that leaves unloaded until then."""

import importlib
import json
import subprocess
import sys

import pytest

import lionagi.conversation
import lionagi.ln
from lionagi.ln import lazy_import


@pytest.mark.parametrize("package", [lionagi, lionagi.ln, lionagi.conversation])
def test_each_public_name_is_found_and_then_kept(package):
    for name in package.__all__:
        found = getattr(package, name)
        assert found is not None and vars(package)[name] is found
    with pytest.raises(
        AttributeError, match=f"^module '{package.__name__}' has no attribute 'No'$"
    ):
        package.No


def test_the_names_of_lionagi_are_in_order_and_those_of_ln_are_listed():
    dunder, *names = lionagi.__all__
    assert (dunder, names) == ("__version__", sorted(names))
    assert {*lionagi.ln.__all__, "concurrency", "fuzzy", "types"} <= {*dir(lionagi.ln)}


@pytest.mark.parametrize(
    ("module", "name"),
    [
        ("lionagi", "Graph"),
        ("lionagi", "Edge"),
        ("lionagi", "Node"),
        ("lionagi.protocols", "graph"),
        ("lionagi.operations", "OperationGraphBuilder"),
        ("lionagi.operations", "flow_stream"),
        ("lionagi.operations.flow", "flow"),
    ],
)
def test_what_a_flow_no_longer_needs_cannot_be_imported(module, name):
    with pytest.raises(ImportError, match=name):
        exec(f"from {module} import {name}", {})


@pytest.mark.parametrize(
    ("program", "loaded", "not_loaded"),
    [
        (
            "import lionagi",
            ["lionagi.ln"],
            [
                "lionagi.ln._async_call",
                "lionagi.ln._to_list",
                "lionagi.ln._utils",
                "lionagi.ln.concurrency",
            ],
        ),
        ("from lionagi.ln import concurrency", ["lionagi.ln.concurrency"], []),
        ("import lionagi.ln as ln; ln.concurrency.run_sync", ["lionagi.ln.concurrency"], []),
        ("from lionagi.ln import alcall", ["lionagi.ln.concurrency"], []),
        (
            "from lionagi.ln import to_list",
            ["lionagi.ln._to_list"],
            ["lionagi.ln.concurrency"],
        ),
        (
            "from lionagi.ln import now_utc; now_utc()",
            ["lionagi.ln._utils"],
            ["lionagi.ln.concurrency"],
        ),
        ("from lionagi.ln import lcall", ["lionagi.ln._list_call"], ["lionagi.ln._to_list"]),
        (
            "import lionagi.ln.types",
            ["lionagi.ln.types"],
            ["pydantic", "lionagi.operations", "lionagi.conversation", "lionagi.backends"],
        ),
        (
            "from lionagi.ln import is_pydantic_model_class as f; assert not f(42)",
            ["lionagi.ln._utils"],
            ["pydantic"],
        ),
        (
            "from lionagi.ln import is_pydantic_model_class as f; assert not f(int)",
            ["pydantic"],
            [],
        ),
    ],
)
def test_a_new_process_loads_what_was_asked_for(program, loaded, not_loaded):
    """Any warning on the way is an error."""
    program += "; import json, sys; print(json.dumps([*sys.modules]))"
    done = subprocess.run(
        [sys.executable, "-W", "error", "-c", program], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    modules = {*json.loads(done.stdout)}
    assert {*loaded} <= modules and not {*not_loaded} & modules


# `lazy_import` itself

FILES = {
    "__init__": "",
    "exports": "value = object()",
    "broken": "raise ImportError('its own failure')",
    "dependency": "import zz_lazy_missing",
    "invalid": "def broken(:",
}


@pytest.fixture
def package(tmp_path, monkeypatch):
    (tmp_path / "zz_lazy").mkdir()
    for name, source in FILES.items():
        (tmp_path / "zz_lazy" / f"{name}.py").write_text(source)
    monkeypatch.syspath_prepend(str(tmp_path))
    yield "zz_lazy"
    for name in [name for name in sys.modules if name.partition(".")[0] == "zz_lazy"]:
        del sys.modules[name]


@pytest.mark.parametrize("namespace", [{"__package__": "zz_lazy"}, {}])
@pytest.mark.parametrize(("name", "there"), [("Alias", "value"), ("value", None)])
def test_it_is_the_object_of_the_module_and_kept_under_the_name_asked_for(
    package, namespace, name, there
):
    kept = dict(namespace)
    found = lazy_import(name, {name: ("exports", there)}, f"{package}.facade", kept)
    assert found is importlib.import_module(f"{package}.exports").value
    assert kept == {**namespace, name: found}


@pytest.mark.parametrize(
    ("target", "error", "match"),
    [
        (("absent", "value"), ModuleNotFoundError, "'zz_lazy.absent'"),
        (("dependency", "value"), ModuleNotFoundError, "'zz_lazy_missing'"),
        (("broken", "value"), ImportError, "^its own failure$"),
        (("invalid", "value"), SyntaxError, None),
        (("exports", "absent"), AttributeError, "'zz_lazy.exports'"),
    ],
)
def test_a_failure_is_raised_as_it_is_and_nothing_is_kept(package, target, error, match):
    kept = {"__package__": package}
    with pytest.raises(error, match=match) as caught:
        lazy_import("Asked", {"Asked": target}, package, kept)
    assert type(caught.value) is error
    assert kept == {"__package__": package}


def test_a_name_that_is_not_listed_imports_nothing(package):
    kept = {"__package__": package}
    with pytest.raises(AttributeError, match="^module 'zz_lazy' has no attribute 'Other'$"):
        lazy_import("Other", {"value": ("exports", "value")}, package, kept)
    assert kept == {"__package__": package}
    assert f"{package}.exports" not in sys.modules
