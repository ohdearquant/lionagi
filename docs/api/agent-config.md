# `AgentSpec` and `create_agent()`

```python
from lionhub.agent import AgentSpec, create_agent, PermissionPolicy
from lionhub.agent.hooks import guard_destructive, guard_paths, log_tool_call
```

`AgentSpec` captures what an agent needs — role/identity, model, tools, hooks, permissions,
emission grants — in a single serializable object. `create_agent()` wires it into a
ready-to-use `Branch`.

---

## `AgentSpec`

```python
@dataclass
class AgentSpec(HooksMixin)
```

Source: `lionhub/src/lionhub/agent/spec.py`

An `AgentSpec` pairs a `Profile` (role + modes identity) with runtime concerns. Build one with
`AgentSpec.compose(role, ...)` or the `AgentSpec.coding()` preset rather than constructing the
dataclass directly.

### Fields

| Field | Type | Default | Notes |
|-------|------|---------|-------|
| `profile` | `Profile` | — | Role + modes identity (set by `compose()`) |
| `model` | `str \| None` | `None` | Model spec: `"provider/model"` or bare alias |
| `effort` | `str \| None` | `None` | Override effort level (e.g. `"high"`, `"xhigh"`) |
| `tools` | `tuple[str, ...]` | `()` | Tool presets to register: `"coding"`, `"reader"`, `"editor"`, `"bash"`, `"search"` |
| `permissions` | `PermissionPolicy \| None` | `None` | Permission rules; see `PermissionPolicy` |
| `grant_emissions` | `bool` | `True` | Grant the role's declared capability-emission models |
| `emits` | `tuple \| None` | `None` | Override *what* is granted; `None` uses the role contract |
| `pack` | `str \| Pack \| None` | `"default"` | Policy pack for the role-policy prompt block |
| `lion_system` | `bool` | `True` | Prepend the lionagi system preamble to the system prompt |
| `extra_prompt` | `str \| None` | `None` | Extra literal prompt text (set via `system_prompt=`) |
| `hook_handlers` | `dict[str, list[Callable]]` | `{}` | Phase-keyed hooks (`"pre:bash"`, `"post:*"`, `"error:editor"`) |
| `cwd` | `str \| None` | `None` | Working directory for tools and MCP discovery |
| `yolo` | `bool` | `False` | Auto-approve all tool calls (pass-through to provider kwargs) |
| `mcp_servers` | `list[str] \| None` | `None` | MCP server names to load from `.mcp.json` |
| `mcp_config_path` | `str \| None` | `None` | Explicit path to `.mcp.json` (overrides auto-discovery) |
| `context_management` | `bool` | `True` | Include the coding toolkit's context tool and prompt guidance |
| `coding_tools` | `tuple[str, ...] \| None` | `None` | The coding tools to bind when `tools` names `"coding"`; `None` binds the default set |

`mcp_servers` and `mcp_config_path` are not `compose()` keyword arguments — set them as
attributes after building the spec:

```python
spec = AgentSpec.coding()
spec.mcp_servers = ["khive"]
spec.mcp_config_path = "/path/to/project/.mcp.json"
```

### Passing environment variables to a stdio MCP server

For a server that LionAGI starts through `MCPConnectionPool`, put `pass_env` on that
server's entry in `.mcp.json`. List the names the server needs. Keep credential values
out of the file. For example, this gives only the `issues` server the parent's `GH_TOKEN`.

```json
{
  "mcpServers": {
    "issues": {"command": "issue-reader", "pass_env": ["GH_TOKEN"]},
    "docs": {"command": "docs-reader"}
  }
}
```

Only trust a server definition you have reviewed. `pass_env` is optional and defaults
to `[]`. Use exact, case-sensitive names with ASCII letters, digits and underscores,
starting with a letter or underscore. Patterns and assignments are invalid. A missing
name produces one debug message and the server still starts.

LionAGI excludes the third-party tokens in ADR-0041 Amendment 17 from automatic
inheritance. A server's own `env` value takes precedence over `pass_env`.
The default pattern filter allows `GH_TOKEN` from either source. A matching custom deny
pattern removes both. The list cannot restore `LIONAGI_STATE_DB_URL` or
`LIONAGI_STATE_AUTO_MIGRATE`. Command trust and the coding tool's environment allowlist
do not grant a server any of these tokens. Restart the server to pick up a changed parent
value.

Studio's connection check also excludes these tokens from automatic inheritance. The
check uses its existing `env` entries and has no `pass_env` field or pool pattern filter.

### Hook methods

Inherited from `HooksMixin`:

```python
spec.pre("bash", handler)       # register a pre-hook for the bash tool
spec.security_pre("bash", guard) # non-negotiable guard, rechecked after user rewrites
spec.post("editor", handler)    # register a post-hook for the editor tool
spec.on_error("*", handler)     # register an error hook for all tools
```

- `pre` hooks: `async (tool_name: str, action: str, args: dict) -> dict | None`
  Return a modified `args` dict to rewrite the call, or raise `PermissionError` to block.
- `security_pre` hooks use the same callable contract, run before user pre-hooks, and
  run again after a user pre-hook rewrites arguments. The secure preset and
  `PermissionPolicy` use this phase.
- `post` hooks: `async (tool_name: str, action: str, args: dict, result: dict) -> dict | None`
  Return a modified `result` dict, or `None` to pass through unchanged.
- Tool name `"*"` matches all tools.

### `AgentSpec.compose()`

```python
@classmethod
def compose(
    cls,
    role: Any,
    *,
    modes: list[Any] | None = None,
    model: str | None = None,
    effort: str | None = None,
    tools: tuple[str, ...] | list[str] = (),
    permissions: Any = None,
    pack: str | Pack | None = "default",
    grant_emissions: bool = True,
    emits: tuple | None = None,
    system_prompt: str | None = None,
    cwd: str | None = None,
    yolo: bool = False,
) -> AgentSpec
```

Build an `AgentSpec` from a role name/object plus optional overrides. `permissions` accepts a
`PermissionPolicy`, a plain dict (YAML-shaped), or a preset name (`"safe"`, `"read_only"`,
`"allow_all"`, `"deny_all"`). `system_prompt` becomes the spec's `extra_prompt`.

```python
spec = AgentSpec.compose("implementer", tools=["coding"], model="openai/gpt-4.1")
```

### `AgentSpec.coding()`

```python
@classmethod
def coding(
    cls,
    *,
    role: str = "implementer",
    model: str | None = None,
    effort: str | None = "high",
    system_prompt: str | None = None,
    cwd: str | None = None,
    secure: bool = True,
    context_management: bool = True,
    **kwargs,
) -> AgentSpec
```

Preset for a coding agent — the `implementer` role by default plus `tools=["coding"]`
(reader, editor, bash, search, code check, code navigation, AST search, and context).
Set `role=` to choose another role. Set `context_management=False` to omit the context
tool and its system-prompt guidance. Extra `**kwargs` flow through to `compose()`.

By default (`secure=True`) it wires two guards in the `security_pre` phase:

- `guard_destructive` as a pre-hook on `bash` — blocks destructive shell commands
  (`rm -rf`, force-push, etc.).
- `guard_paths` as a pre-hook on `reader` and `editor` — restricts file access to the
  workspace root (`cwd` if provided, else `Path.cwd()` at call time).

Set `secure=False` to disable these defaults and manage hooks manually.

```python
spec = AgentSpec.coding(model="openai/gpt-4.1", cwd="/path/to/project")
```

### `AgentSpec.from_yaml()`

```python
@classmethod
def from_yaml(cls, path: str | Path, *, trust_origins: bool = False) -> AgentSpec
```

A normal load treats both model and effort as profile settings. To reproduce
the settings precedence of a spec saved by your own application, pass
`trust_origins=True`. The loader then reads the `model` and `effort` entries
in `setting_origins`. Each must be `explicit`, `profile`, or `default`. Older
files without this mapping load with profile precedence. Only the Python caller
can enable this option. Hook callables and the state of a prepared model live
in the running process.

`setting_origins` also holds `effort_in_model: true` when the spec's effort is
already in the model the caller passes to `create_agent`, which skips effort application
unless the caller overrides the saved choice for this call. `to_yaml` writes the key only when it
is true, and a trusted load reads a missing key as false and refuses a value
that is not `true` or `false`. A normal load ignores it.

Code that builds a spec records the same origins with `set_origins`:

```python
def set_origins(
    self,
    *,
    model: Literal["explicit", "profile", "default"] | None = None,
    effort: Literal["explicit", "profile", "default"] | None = None,
    effort_in_model: bool = False,
) -> None
```

A setting passed as `None` keeps its origin, and any other value outside the
three raises `ValueError`. `effort_in_model` is recorded with the effort's
origin: it is ignored when `effort` is `None`, and setting the effort's origin
without it clears it.

Copies preserve the original settings precedence. Changing a setting with
`dataclasses.replace` makes that setting explicit. Direct assignment also
marks a setting explicit when you assign its existing value.

```yaml
# example .lionagi/agents/coder/coder.yaml
role: implementer
model: openai/gpt-4.1
effort: high
tools: [coding]
context_management: true
system_prompt: |
  You are a coding agent...
permissions:
  mode: rules
  allow:
    reader: ["*"]
    search: ["*"]
    bash: ["git *", "cargo *", "uv *"]
  deny:
    bash: ["rm -rf *", "sudo *"]
```

### `AgentSpec.to_yaml()`

```python
def to_yaml(self, path: str | Path) -> None
```

Save the portable core fields to YAML: role, modes, model, effort, their setting origins, tools, pack,
system prompt, cwd, yolo, lion-system selection, and context management. Runtime
callables, permissions, MCP selection, and emission overrides are not serialized by
`to_yaml()`; persist those separately or set them after loading.

---

## `create_agent()`

```python
async def create_agent(
    config: AgentSpec,
    *,
    load_settings: bool = True,
    project_dir: str | None = None,
    trust_project_settings: bool = False,
    trusted_hook_modules: set[str] | frozenset[str] | None = None,
    chat_model: Any = None,
    effort_in_model: bool | UnsetType = Unset,
    log_config: Any = None,
) -> Branch
```

Source: `lionhub/src/lionhub/agent/factory.py`

Creates a fully configured `Branch` from an `AgentSpec`. Wires: settings → hooks →
system prompt → model → tools → MCP → emissions.

| Param | Type | Default | Notes |
|-------|------|---------|-------|
| `config` | `AgentSpec` | — | Agent specification |
| `load_settings` | `bool` | `True` | Load hooks from `~/.lionagi/settings.yaml` |
| `project_dir` | `str \| None` | `None` | Project root for settings resolution; auto-detected if `None` |
| `trust_project_settings` | `bool` | `False` | Also load `.lionagi/settings.yaml` from the project dir |
| `trusted_hook_modules` | `set[str] \| None` | `None` | Python modules allowed for import-based hooks; defaults to `{"lionhub.agent.hooks"}` |
| `chat_model` | `iModel \| None` | `None` | Prebuilt model or its serialized configuration. Skips `spec.model` parsing. |
| `effort_in_model` | `bool \| UnsetType` | `Unset` | Has the caller already applied effort to the supplied model? |
| `log_config` | `DataLoggerConfig \| dict \| None` | `None` | Logging config forwarded to the `Branch` |

If you already applied the spec's effort to the chat model and any independent
parse model, tell the factory when you pass the model.

```python
branch = await create_agent(spec, chat_model=model, effort_in_model=True)
```

`True` skips only effort application. Profile read restrictions, sandbox policy,
account checks and server selection still apply. Pass `False` to apply the usual
effort rules even if the saved choice was true. Where effort changes the caller's
model, the branch uses a copy sharing the session and executor. Both choices
apply to this call alone. They leave the spec's origins and saved settings intact.

Omitting the argument or passing `Unset` honors the saved choice for a supplied
model. With no supplied model, construction follows the usual named or default
model rules. Passing either boolean without `chat_model` raises `ValueError`.
Values such as `None`, `0` or `1` raise `TypeError` before settings load.

The `AgentSpec` constructor argument `_effort_in_supplied_model` is deprecated.
It remains available without a runtime warning for at least one full minor
release. Use the call above for a prepared model. To record a choice on a spec,
call `spec.set_origins(effort="explicit", effort_in_model=True)`, substituting
the actual effort origin.

A configured Python `pre` hook must resolve to a callable in a trusted module.
If its module, parent package or callable is missing, construction raises
`ConfigurationError` naming the hook and tool. An unrecognized hook entry shape
also fails construction for `pre`. For `post` and `on_error` hooks, an unavailable
target or unrecognized entry produces a warning and the other hooks still register.
An untrusted module raises `PermissionError` in every phase.
An exception while a hook module initializes, including a missing dependency,
propagates in every phase. Settings hooks are registered after both hook
blocks validate, so a corrected settings file can be retried on the same spec.

Returns a `Branch` ready for use with all tools registered and hooks attached.

```python
spec = AgentSpec.coding(model="openai/gpt-4.1")
branch = await create_agent(spec)
response = await branch.operate(
    instruction="Inspect the import cycle and make the smallest safe edit.",
    actions=True,
)
```

`create_agent()` registers tools; it does not change the semantics of `chat()` or
`communicate()`. Use `operate(actions=True)` for a tool-enabled turn or `ReAct()` for
an iterative tool workflow.

**Settings loading order** (project-local wins):

1. `~/.lionagi/settings.yaml` — always loaded when `load_settings=True`
2. `.lionagi/settings.yaml` — loaded only when `trust_project_settings=True`

---

## `PermissionPolicy`

```python
@dataclass
class PermissionPolicy
```

Source: `lionhub/src/lionhub/agent/permissions.py`

Per-tool allow/deny/escalate rules evaluated before each tool call. Three modes:

| Mode | Behavior |
|------|----------|
| `"allow_all"` | All tool calls permitted (default) |
| `"deny_all"` | All tool calls blocked |
| `"rules"` | Check deny → allow → escalate lists; default deny if no rule matches |

### Fields

| Field | Type | Default | Notes |
|-------|------|---------|-------|
| `mode` | `str` | `"allow_all"` | `"allow_all"` \| `"deny_all"` \| `"rules"` |
| `allow` | `dict[str, list[str]]` | `{}` | Tool → list of fnmatch patterns that permit the call |
| `deny` | `dict[str, list[str]]` | `{}` | Tool → list of fnmatch patterns that block the call |
| `escalate` | `dict[str, list[str]]` | `{}` | Tool → list of patterns that trigger `on_escalate` |
| `on_escalate` | `Callable \| None` | `None` | Async callable invoked on escalation; return `True` to allow, a `dict` to rewrite args |

Tool names in `allow`/`deny`/`escalate` are normalized: `"bash_tool"` → `"bash"`, etc.
`"*"` as a tool key applies to all tools.

### Preset class methods

```python
PermissionPolicy.allow_all()   # mode="allow_all"
PermissionPolicy.deny_all()    # mode="deny_all"

# reader + search allowed; editor + bash denied
PermissionPolicy.read_only()

# reader + editor + search allowed; dangerous bash commands denied; other bash → escalate
PermissionPolicy.safe()
```

### `from_dict()`

```python
@classmethod
def from_dict(cls, data: dict) -> PermissionPolicy
```

Build from a plain dict (e.g. loaded from YAML):

```python
policy = PermissionPolicy.from_dict({
    "mode": "rules",
    "allow": {"reader": ["*"], "bash": ["git *", "uv *"]},
    "deny": {"bash": ["rm *", "sudo *"]},
})
```

### Pattern matching

For the `bash` tool, patterns are matched against the command string.
For `editor` and `reader`, patterns are matched against the file path.
Shell control operators (`;`, `&&`, `||`, `|`, backticks, `$()`, redirects) in bash commands
are blocked unconditionally before pattern matching — they cannot be allow-listed.

### Using with `AgentSpec`

```python
# Preset name (resolved by compose())
spec = AgentSpec.compose("implementer", tools=["coding"], permissions="safe")

# Dict form (round-trips through YAML)
spec.permissions = PermissionPolicy.from_dict({
    "mode": "rules",
    "allow": {"reader": ["*"], "bash": ["git *"]},
    "deny": {"bash": ["rm *"]},
})

# Object form (code-only)
spec.permissions = PermissionPolicy.safe()
```

---

## Built-in hooks

Source: `lionhub/src/lionhub/agent/hooks.py`

### `guard_destructive`

```python
async def guard_destructive(tool_name: str, action: str, args: dict) -> dict | None
```

Pre-hook for `bash`. Raises `PermissionError` when the command matches a destructive pattern:
`rm -rf`, `git push --force`, `git reset --hard`, `git clean -fd`, `DROP TABLE`,
`DROP DATABASE`, `TRUNCATE TABLE`, `mkfs`, `dd if=`, writes to `/dev/sd*`.

```python
spec.pre("bash", guard_destructive)
```

### `guard_paths()`

```python
def guard_paths(
    allowed_paths: list[str] | None = None,
    denied_paths: list[str] | None = None,
) -> Callable
```

Factory that returns a pre-hook restricting file access by path. Applied to `reader` and `editor`.

- `allowed_paths`: if set, any path outside these roots raises `PermissionError`. A relative
  path resolves against the first allowed root, and the resulting candidate — like any
  absolute path — is accepted if it resolves under any configured root.
- `denied_paths`: patterns (absolute paths, filenames, or substrings) that are always blocked.

Workspace containment delegates to `lionagi.libs.path_safety.resolve_workspace_path`: a direct
symlink (even one whose target is inside the workspace) is refused before it is followed, and a
fixed set of protected basenames (`.env`, `.netrc`, SSH private keys, `.htpasswd`) is denied even
when no `denied_paths` are supplied, matched case-insensitively so a spelling like `.ENV` is
denied on case-insensitive filesystems too. With no `allowed_paths` configured, path access is
deny-only — the process working directory is never treated as an implicit allowlist — but the
same symlink refusal and protected-basename floor still apply before `denied_paths` is checked.

This guard validates a pathname at check time; it does not hold a descriptor across the check
and the tool's later I/O. A racing filesystem mutation between the check and that I/O (for
example, swapping a validated regular file for a symlink) is outside this guard's threat model —
it assumes a cooperative filesystem, not an adversarial one under concurrent write access.

```python
spec.pre("reader", guard_paths(allowed_paths=["/path/to/project/"]))
spec.pre("editor", guard_paths(denied_paths=[".env", "*.key"]))
```

### `log_tool_call`

```python
async def log_tool_call(tool_name: str, action: str, args: dict, result: dict) -> dict | None
```

Post-hook for any tool. Logs `tool=<name> action=<action> success=<bool>` at `INFO` level
via the standard `logging` module. Returns `None` (does not modify result).

```python
spec.post("*", log_tool_call)
```

`log_tool_use` remains as a deprecated compatibility alias and emits a
`DeprecationWarning`; new code should import `log_tool_call`.

### `auto_format_python`

```python
async def auto_format_python(tool_name: str, action: str, args: dict, result: dict) -> dict | None
```

Post-hook for `editor`. Runs `ruff format <file_path>` on successfully edited `.py` files.

```python
spec.post("editor", auto_format_python)
```

---

Next: [`SandboxSession`](sandbox.md) — isolated worktree execution
