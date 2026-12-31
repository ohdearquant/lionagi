"""lionagi type definitions."""

# Lazy type resolution: try fields → models → protocols.types
_lazy_type_cache: dict[str, object] = {}

_SOURCE_MODULES = ("operations.fields", "models", "protocols.types")


def __getattr__(name: str):
    value = _find(name)
    if name.startswith("_"):
        return value
    from lionagi._removed import LEFT, warn_removed_name

    instead = (
        LEFT["lionagi.protocols.types"].get(name)
        or LEFT["lionagi.models"].get(name)
        or LEFT["lionagi.operations"].get(name)
        or "import it from lionagi.operations.fields"
    )
    warn_removed_name("name", name=name, module="lionagi.types", instead=instead)
    return value


def _find(name: str) -> object:
    if name in _lazy_type_cache:
        return _lazy_type_cache[name]

    from lionagi.ln import import_module

    for mod_path in _SOURCE_MODULES:
        try:
            mod = import_module(f".{mod_path}", package=__name__.rpartition(".")[0])
            if hasattr(mod, name):
                obj = getattr(mod, name)
                _lazy_type_cache[name] = obj
                return obj
        except (ImportError, AttributeError):
            continue

    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")
