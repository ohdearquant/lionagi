"""Build the checked feature-boundary inventory from the ownership rules below.

The generated file is reviewed data, not a runtime registry. New top-level
packages and new requirements need an explicit ownership rule.
"""

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Longer prefixes override broader ones. Owners name a feature, not a team.
MODULE_RULES = {
    "lionagi.ln": ("foundation", "primitives"),
    "lionagi.libs": ("foundation", "utilities"),
    "lionagi.libs.credential_fields": ("foundation", "credential_fields"),
    "lionagi.libs.path_safety": ("foundation", "path_safety"),
    "lionagi.libs.schema": ("foundation", "schema"),
    "lionagi.libs.validate": ("foundation", "validation"),
    "lionagi.migration": ("foundation", "compatibility"),
    "lionagi.models": ("foundation", "models"),
    "lionagi.protocols": ("sdk", "protocols"),
    "lionagi.protocols._concepts": ("contracts", "protocol_contracts"),
    "lionagi.protocols.context_providers": ("contracts", "context_contracts"),
    "lionagi.protocols.flow_requests": ("contracts", "flow_contracts"),
    "lionagi.protocols.ids": ("foundation", "identity"),
    "lionagi.protocols.memory": ("contracts", "memory_contracts"),
    "lionagi.protocols.types": ("contracts", "protocol_contracts"),
    "lionagi.protocols.generic": ("foundation", "collections"),
    "lionagi.protocols.generic.processor": ("sdk", "event_processing"),
    "lionagi.protocols.action": ("sdk", "tools"),
    "lionagi.protocols.graph": ("sdk", "graph"),
    "lionagi.protocols.messages": ("sdk", "messages"),
    "lionagi.conversation": ("sdk", "conversation"),
    "lionagi.session": ("sdk", "session"),
    "lionagi._runs": ("sdk", "runs"),
    "lionagi.operations": ("sdk", "operations"),
    "lionagi.runtime": ("sdk", "runtime"),
    "lionagi.service": ("sdk", "model_invocation"),
    "lionagi.service.accounts": ("adapter", "accounts"),
    "lionagi.service.connections": ("adapter", "provider_connections"),
    "lionagi.service.connections.endpoint_config": ("contracts", "provider_contracts"),
    "lionagi.service.connections.provider_catalog": ("contracts", "provider_contracts"),
    "lionagi.service.connections.registry": ("sdk", "provider_registry"),
    "lionagi.service.connections._provider_compat": ("sdk", "provider_registry"),
    "lionagi.service.types": ("contracts", "provider_contracts"),
    "lionagi.adapters": ("adapter", "data_adapters"),
    "lionagi.backends": ("adapter", "backends"),
    "lionagi.handlers": ("adapter", "handlers"),
    "lionagi.hooks": ("adapter", "hooks"),
    "lionagi.plugins": ("adapter", "plugins"),
    "lionagi.testing": ("root", "testing"),
    "lionagi.studio": ("root", "studio"),
}


ROOT_MODULES = {
    "lionagi": ("sdk", "public_api"),
    "lionagi._class_registry": ("foundation", "class_registry"),
    "lionagi._deprecation": ("foundation", "compatibility"),
    "lionagi._errors": ("contracts", "errors"),
    "lionagi._feature_errors": ("contracts", "errors"),
    "lionagi._lionagi_dir_trust": ("sdk", "configuration"),
    "lionagi._moved": ("foundation", "compatibility"),
    "lionagi._paths": ("foundation", "path_configuration"),
    "lionagi._provider_errors": ("contracts", "errors"),
    "lionagi._removed": ("foundation", "compatibility"),
    "lionagi._settings": ("sdk", "configuration"),
    "lionagi._state_refusal": ("contracts", "errors"),
    "lionagi._types": ("foundation", "types"),
    "lionagi.config": ("sdk", "configuration"),
    "lionagi.settings": ("sdk", "configuration"),
    "lionagi.utils": ("foundation", "serialization"),
    "lionagi.version": ("foundation", "version"),
}

# Migration notes identify a destination, not a current owner. Mixed modules
# keep their current owner; the destination names the extracted portion.
TARGET_RULES: dict[str, str] = {}

REQUIREMENT_GROUPS = {
    ("foundation", "concurrency"): "anyio sniffio",
    ("foundation", "serialization"): "json-repair orjson pyyaml toml tomli",
    ("foundation", "models"): "pydantic",
    ("foundation", "version"): "packaging",
    ("sdk", "configuration"): "pydantic-settings python-dotenv",
    ("sdk", "model_invocation"): "aiocache httpx tiktoken",
    ("adapter", "provider_openai"): "markdown-it-py",
    ("adapter", "state"): "aiosqlite sqlalchemy pydapter asyncpg",
    ("adapter", "process_inspection"): "psutil",
    ("adapter", "ruvector"): "ruvector numpy",
    ("adapter", "provider_ollama"): "ollama tqdm",
    ("adapter", "provider_ag2"): "ag2",
    ("adapter", "data_adapters"): "pandas xmltodict",
    ("sdk", "graph"): "networkx",
    ("root", "mcp"): "fastmcp mcp",
    ("root", "studio"): "fastapi uvicorn starlette croniter",
    ("root", "cli"): "rich",
    ("root", "build"): "hatchling",
    (
        "root",
        "testing",
    ): "pytest pytest-asyncio pytest-cov pytest-xdist pytest-timeout trio hypothesis pyarrow msgspec testcontainers",
    ("root", "development"): "ipython ruff",
    (
        "root",
        "documentation",
    ): "mkdocs mkdocs-material mkdocs-minify-plugin mkdocstrings mkdocstrings-python",
    (
        "root",
        "dependency_constraints",
    ): "authlib python-multipart pyjwt urllib3 cryptography requests pygments pymdown-extensions opentelemetry-api dnspython joserfc",
}


def match(mapping, name):
    candidates = (key for key in mapping if name == key or name.startswith(key + "."))
    key = max(candidates, key=len, default=None)
    return mapping[key] if key else None


def module_name(path):
    parts = list(path.relative_to(ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "scripts/feature_boundaries.json")
    args = parser.parse_args(argv)
    modules = {}
    for path in sorted((ROOT / "lionagi").rglob("*.py")):
        name = module_name(path)
        assignment = ROOT_MODULES.get(name) or match(MODULE_RULES, name)
        if not assignment or name in modules:
            raise ValueError(f"missing or duplicate module ownership: {name}")
        layer, owner = assignment
        entry = {"layer": layer, "owner": owner}
        target = match(TARGET_RULES, name)
        if target:
            entry["target_owner"] = target
        modules[name] = entry
    requirements = {}
    for (layer, owner), names in REQUIREMENT_GROUPS.items():
        for name in names.split():
            if name in requirements:
                raise ValueError(f"duplicate requirement ownership: {name}")
            requirements[name] = {"layer": layer, "owner": owner}
    for name, users in {"tqdm": ["development"], "starlette": ["mcp"]}.items():
        if name not in requirements:
            raise ValueError(f"missing requirement ownership for secondary users: {name}")
        requirements[name]["secondary_users"] = users
    destination = args.output
    exceptions = (
        json.loads(destination.read_text(encoding="utf-8"))["exceptions"]
        if destination.exists()
        else []
    )
    inventory = {
        "version": 1,
        "modules": modules,
        "requirements": dict(sorted(requirements.items())),
        "external_targets": {"lionhub": {"layer": "root", "owner": "lionhub (downstream package)"}},
        "exceptions": exceptions,
    }
    destination.write_text(
        json.dumps(inventory, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
