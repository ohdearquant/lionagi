# ADR-0027: Model-service facade and endpoint resolution

- **Status**: Accepted
- **Kind**: Retrospective
- **Area**: service-providers
- **Date**: 2026-07-09
- **Relations**: none

## Context

LionAGI presents one model-facing object even though the work behind that object may be an HTTP
request, a local subprocess, an in-process agent, or a remote agent. The current service package
grew around four concrete problems.

**P1 — Callers need one lifecycle owner.** A caller should not have to derive a provider from a
model string, select an endpoint class, create a call event, configure rate limiting, attach hooks,
retain a provider session identifier, and stop background tasks separately. `iModel` performs all
of those jobs; `iModelManager` provides named ownership for multiple `iModel` instances
(`lionagi/service/imodel.py`; `iModel`, and `lionagi/service/manager.py`; `iModelManager`).

**P2 — Provider and endpoint selection needs one authority.** Provider packages register endpoint
classes, but callers select them by strings such as `openai/chat`, `codex/cli`, or
`ag2/groupchat`. `EndpointRegistry` is the only resolver and materializes a typed, immutable
`EndpointMeta` record on each registered class
(`lionagi/service/connections/registry.py`; `EndpointRegistry`, `EndpointMeta`).

**P3 — HTTP and agentic transports share a call boundary but not transport mechanics.** HTTP
adapters need headers, payload validation, SSRF checks, sessions, status handling, retry, circuit
breaking, and SSE/NDJSON projection. Subprocess and in-process adapters need process or agent
lifecycle control instead. Both still need the same `APICalling` event, hook boundary, normalized
`StreamChunk` output, and executor ownership
(`lionagi/service/connections/endpoint.py`; `Endpoint`,
`lionagi/service/connections/agentic_endpoint.py`; `AgenticEndpoint`, and
`lionagi/service/connections/api_calling.py`; `APICalling`).

**P4 — Vendor grammar must remain vendor-owned.** Request models, endpoint defaults, payload
adaptation, command flags, event parsing, and provider safety settings change at provider cadence.
They live under `lionagi/providers/`; moving them into the generic service layer would make the
service layer a vendor switch statement.

**P5 — The organic resolver is permissive and order-sensitive.** A provider lookup is
case-sensitive even though the resulting `EndpointConfig` lowercases `provider`. Bundled modules
are imported from a fixed list and an `ImportError` is ignored. An unmatched single-endpoint
provider accepts any endpoint string. Any remaining miss becomes a generic endpoint with an
OpenAI-compatible request shape, but `openai_compatible` remains its default `False`. A misspelling,
an unavailable bundled adapter, and an intentional custom compatible service therefore converge on
the same fallback path (`lionagi/service/connections/registry.py`; `EndpointRegistry.match`,
`_import_all_providers`, and `lionagi/service/connections/endpoint_config.py`;
`EndpointConfig._validate_provider`).

> This describes the resolver as it stood when this ADR was written. Delta #1 below (#2026) has
> since resolved the ignored-import and unconditional-fallback parts of this problem statement: a
> failed bundled import is now classified and logged, and the generic fallback requires explicit
> opt-in for a genuinely unrecognized provider. A registered provider is never routed through this
> fallback path for an unmatched endpoint.

The shipped spine is:

```text
Caller / Branch
      |
      v
   iModel ---------> RateLimitedAPIExecutor + service-call hooks
      |
      v
EndpointRegistry ---> EndpointMeta ---> Endpoint | AgenticEndpoint
                                         ^              ^
                                         |              |
                                  HTTP adapters   agentic adapters
                                         +--- lionagi/providers ---+
```

| Concern | Decision |
|---------|----------|
| Caller-facing lifecycle and model registry | D1: `iModel` owns one resolved endpoint, executor, hook registry, and provider session; `iModelManager` owns named facades. |
| Provider/endpoint discovery | D2: `EndpointRegistry` is the sole resolver, populated by provider decorators and a fixed lazy bootstrap list. |
| Generic execution boundary | D3: `Endpoint` and `AgenticEndpoint` execute through `APICalling` and normalize streams as `StreamChunk`; HTTP-only mechanics stay on `Endpoint`. |
| Vendor ownership | D4: provider packages own request schemas, defaults, mappings, event grammars, and agentic mechanics. |

This retrospective ADR deliberately does **not** decide:

- Validated catalog authoring, collision policy, import diagnostics, or explicit compatible fallback;
  ADR-0028 owns that target.
- Bounded admission, unified deadlines, cancellation ownership, or stream retry; ADR-0029 owns that
  target.
- The normalized agentic conformance suite and transport capability vocabulary; ADR-0030 owns that
  target.
- General hook composition or event-bus behavior; the hooks ADR owns call-boundary hook policy.
- Final package ownership for token estimation or MCP client security. Their consumers and failure
  contracts differ, so they remain migration deltas rather than part of this facade decision.

## Decision

### D1 — `iModel` is the model-service lifecycle facade

`iModel` is the object callers construct, invoke, stream, copy, serialize, and close. Callers do not
instantiate provider classes as the normal model API. The shipped constructor is
(`lionagi/service/imodel.py`; `iModel.__init__`):

```python
class iModel:
    def __init__(
        self,
        provider: str = None,
        base_url: str = None,
        endpoint: str | Endpoint = "chat",
        api_key: str = None,
        queue_capacity: int | None = None,
        capacity_refresh_time: float = 60,
        interval: float | None = None,
        limit_requests: int = None,
        limit_tokens: int = None,
        concurrency_limit: int | None = None,
        streaming_process_func: Callable = None,
        provider_metadata: dict | None = None,
        hook_registry: HookRegistry | dict | None = None,
        exit_hook: bool = False,
        id: UUID | str = None,
        created_at: float | None = None,
        **kwargs,
    ) -> None: ...

    async def create_event(
        self,
        create_event_type: type[Event] = APICalling,
        create_event_exit_hook: bool = None,
        create_event_hook_timeout: float = 10.0,
        create_event_hook_params: dict = None,
        pre_invoke_event_exit_hook: bool = None,
        pre_invoke_event_hook_timeout: float = 30.0,
        pre_invoke_event_hook_params: dict = None,
        post_invoke_event_exit_hook: bool = None,
        post_invoke_event_hook_timeout: float = 30.0,
        post_invoke_event_hook_params: dict = None,
        **kwargs,
    ) -> APICalling: ...

    def create_api_calling(
        self, include_token_usage_to_model: bool = False, **kwargs
    ) -> APICalling: ...

    async def invoke(self, api_call: APICalling = None, **kw) -> APICalling: ...
    async def stream(self, api_call=None, **kw) -> AsyncGenerator: ...
    async def close(self) -> None: ...
    def copy(self, share_session: bool = False) -> iModel: ...
```

The `create_event()` annotation and every successful implementation path return the
`APICalling` alone.

`iModelManager` is a string-keyed registry with two conventional keys and isolated concurrent
shutdown (`lionagi/service/manager.py`; `iModelManager`):

```python
class iModelManager(Manager):
    def __init__(self, *args: iModel, **kwargs): ...
    @property
    def chat(self) -> iModel | None: ...
    @property
    def parse(self) -> iModel | None: ...
    def register_imodel(self, name: str, model: iModel): ...
    async def shutdown(self, *, per_model_timeout: float = 10.0) -> None: ...
```

**Exact semantics**

- **Model specification.** If `kwargs["model"]` contains `/` and no provider was supplied, the
  prefix becomes the provider and is removed from the model. If the model has no `/`, the configured
  default chat provider is used. An explicit `provider` wins.
- **Endpoint object.** Passing an `Endpoint` instance bypasses string resolution. Otherwise
  `match_endpoint(provider, endpoint, **kwargs)` is the only selection path. An explicit `provider`
  and `base_url` overwrite the resolved configuration after construction.
- **Identity.** `id` is normalized through `ID.get_id`; otherwise a new UUID is generated.
  `created_at` must be a float timestamp when supplied; otherwise current UTC time is stored.
- **Executor ownership.** Each facade creates exactly one `RateLimitedAPIExecutor`; copies receive a
  fresh facade id and executor. The endpoint config is deep-copied, while the existing retry and
  circuit-breaker objects are passed to the copied endpoint. Provider runtime handlers are copied
  through `Endpoint.copy_runtime_state_to()`.
- **Event construction.** `create_event()` optionally runs a pre-create hook, builds an
  `APICalling`, and attaches pre/post invocation hooks. A pre-create exit raises its cause before
  the call event is returned. Event types other than `HookedEvent` subclasses are rejected; the
  error text states that only `APICalling` is supported.
- **Resume injection.** For an `AgenticEndpoint`, `create_api_calling()` injects the stored endpoint
  session id as `resume` only when neither `resume` nor `session_id` was supplied. Runtime transport
  arguments declared by the endpoint are removed from provider data and stored in
  `APICalling.call_kwargs`.
- **One-shot invocation.** `invoke()` starts the executor if necessary, appends the event, forwards
  pending work through the processor, and waits at most 10 seconds if the event remains pending or
  processing. Timeout is swallowed. The event is then removed from executor ownership even if it is
  still non-terminal. A returned agentic response dict containing `session_id` updates endpoint
  state. Any exception escaping this sequence is wrapped as `ValueError("Failed to invoke API
  call: ...")`.
- **Streaming invocation.** `stream()` appends only calls it creates itself. It starts the executor,
  acquires the processor semaphore if one exists, and calls `api_call.stream()` directly; it does
  not enqueue through `forward()` and therefore does not ask the rate/token permission method. Each
  yielded item passes through the hook registry or `streaming_process_func`. The event is removed
  from the executor pile in `finally`. Ordinary exceptions are wrapped as `ValueError`; cancellation
  is a `BaseException`, so it reaches `finally` and propagates.
- **Chunk processing.** A registered chunk hook takes priority over `streaming_process_func`. A hook
  exit raises its supplied cause or a `RuntimeError`. With no handler, the original chunk is yielded.
- **Serialization.** `to_dict()` stores id, creation time, provider metadata, endpoint state, and by
  default processor config. Request schemas are omitted unless explicitly requested. `from_dict()`
  reconstructs an endpoint, resolves a fresh registered endpoint to recover environment-backed API
  key state, overlays serialized config, and restores executor config.
- **Close and manager shutdown.** `close()` stops the executor. Manager shutdown closes all models
  concurrently, gives each model an independent timeout, logs and swallows timeout, exception, and
  cancellation failures, and returns immediately for an empty registry.
- **Name conflict.** Registering the same manager key again replaces the prior model. There is no
  duplicate-name error and no automatic close of the displaced model.

Current numeric defaults are recorded rather than rationalized after the fact:

| Value | Shipped meaning | Recorded rationale |
|-------|-----------------|--------------------|
| `capacity_refresh_time=60` seconds | Default fixed-window replenishment cadence. | Inherited; no design rationale is recorded in source. |
| API `queue_capacity=100` | Processor cycle capacity and fallback executor concurrency property; it is not a physical queue bound. | Inherited; no design rationale is recorded. |
| Agentic `queue_capacity=10`, `concurrency_limit=3` | Defaults from `AgenticEndpoint`; individual adapters may override. | Inherited; no numeric rationale is recorded. |
| Hook timeouts `10/30/30` seconds | Pre-create, pre-invocation, and post-invocation local caps. | The split is shipped; no numeric rationale is recorded. |
| `invoke()` wait `10` seconds | Safety wait before the event is popped and returned. | Inherited; source records the behavior but no numeric rationale. |
| Manager close `10` seconds per model | Prevents one close from blocking all other closes. | Isolation is documented; the exact number is inherited. |

**Why this way.** A single facade keeps provider selection, event creation, hook attachment,
executor lifetime, serialization, and session state from being reimplemented by Branch and every
operation. `iModelManager` adds only named ownership and shutdown rather than another dispatch
abstraction. The cost is a broad facade: admission defects and provider-session details can leak
into an object that callers otherwise treat as a model client.

### D2 — `EndpointRegistry` is the sole endpoint resolver

Provider classes register by decorator. Registration attaches `_ENDPOINT_META` to the class and
appends a registry entry. The shipped metadata contract is
(`lionagi/service/connections/registry.py`; `EndpointType`, `EndpointMeta`):

```python
class EndpointType(Enum):
    API = "api"
    AGENTIC = "agentic"

@dataclass(frozen=True, slots=True)
class EndpointMeta:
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

    def create_config(self, **overrides: Any): ...
```

The registration and lookup surface is:

```python
class EndpointRegistry:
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
    ): ...

    @classmethod
    def match(cls, provider: str, endpoint: str = "", **kwargs) -> Any: ...

    @classmethod
    def list_providers(cls) -> list[dict[str, Any]]: ...

# defined in lionagi/service/connections/match_endpoint.py, not registry.py
def match_endpoint(provider: str, endpoint: str, **kwargs) -> Endpoint: ...
```

`EndpointMeta.create_config()` supplies these registration-derived defaults:

```python
{
    "name": f"{provider}_{endpoint}",
    "provider": provider,
    "base_url": declared_base_url or ("internal" if agentic else ""),
    "endpoint": endpoint,
    # agentic -> "internal"; declared api_key_env -> settings value, or the
    # "dummy-key-for-testing" sentinel when the env var is unset; no declared
    # api_key_env (e.g. Ollama) -> None
    "api_key": api_key,
    "request_options": options,
    "timeout": 3600 if agentic else 600,
    "auth_type": declared_auth_type or "bearer",
    "content_type": declared_content_type or "application/json",
    "method": "POST",
}
```

The 3,600-second agentic cap, 600-second registered API cap, and 300-second generic
`EndpointConfig` default are inherited values with no recorded numeric rationale. They are
transport caps, not a propagated request deadline.

The fixed bootstrap currently materializes the following source-owned catalog; the scripted row is
test support but is imported through the same bootstrap
(`lionagi/service/connections/registry.py`; `_import_all_providers`):

| Provider family | Registered endpoints | Family |
|-----------------|----------------------|--------|
| `openai` | chat, speech, transcription, image generation/edit, embeddings, responses | API |
| `anthropic` | messages | API |
| `ollama` | chat, embeddings, generate | API |
| `tavily`, `exa`, `firecrawl` | search/extract, search/contents/similar, scrape/map/crawl | API |
| `perplexity`, `deepseek`, `gemini`, `openrouter` | chat | API |
| `nvidia_nim` | chat, embeddings | API |
| `groq` | chat, transcription | API |
| `codex`, `claude_code`, `gemini_code`, `pi` | one CLI endpoint each | Agentic |
| `ag2` | group chat, in-process agent, remote NLIP | Agentic |
| `scripted` | chat/CLI aliases | Agentic test support |

**Exact semantics**

- **Lazy bootstrap.** The first `match()` or `list_providers()` call imports the fixed modules under
  a process-local lock. `_loaded` is set after the loop. Later calls do not rescan modules.
- **Import failure (resolved by #2026).** Was: each `ImportError` ignored without a diagnostic.
  Now: a genuinely-missing optional dependency logs at debug, a broken bundled module logs a
  warning naming the module and the error; other exception types still escape and prevent
  `_loaded` from being set.
- **Registration order.** Entries are appended. Canonical-key and alias collision validation was
  added by #2026 (a provider/alias already claimed by a *different* canonical provider raises
  `ProviderAliasCollisionError`); re-registering the same provider under multiple endpoints
  remains expected and unvalidated beyond that.
- **Provider match.** The raw provider must equal the canonical string or one of its aliases. The
  comparison is case-sensitive and does not trim. Normalization in `EndpointConfig` happens only
  after a class or fallback has already been chosen.
- **Endpoint match.** Empty endpoint selects the first entry for the provider. Otherwise canonical
  endpoint or alias selects the first match. Punctuation is literal.
- **Single-endpoint provider.** If a provider has exactly one canonical registration, any unmatched
  non-empty endpoint selects it. The requested endpoint string is not retained as a mismatch.
- **Miss (resolved by #2026).** Was: every miss silently created the base `Endpoint` with provider
  as supplied. Now: a `provider` matching no registration raises `ProviderNotFoundError` naming
  every registered provider, unless the caller passes `openai_compatible=True` or (deprecated,
  warns) `base_url=`; a `provider` that *is* registered but lacks the requested endpoint still
  falls through to the generic `Endpoint` (provider as supplied, endpoint or `chat/completions`,
  bearer JSON POST settings, `requires_tokens=True`, name `openai_compatible_chat`,
  `openai_compatible=True`), since the provider identity was never in question.
- **Instantiation.** A match instantiates `entry.cls(None, **kwargs)`; class metadata creates a fresh
  `EndpointConfig`. Registry entries store classes and immutable metadata, not shared endpoint
  instances.
- **Inspection.** `list_providers()` returns one dict per entry with exactly `provider`, `endpoint`,
  `aliases`, `type`, `class`, and `options`. Provider aliases, URLs, auth, availability, and ignored
  imports are absent.
- **Restart.** Registry state is process-local. A restart resets entries and `_loaded`; imports
  reconstruct the catalog.

**Why this way.** Decorator registration keeps each concrete adapter beside its schema and avoids a
large construction switch. A single registry prevents caller-specific routing rules. The lazy fixed
bootstrap makes built-in discovery deterministic, but it creates a dependency from generic service
code back to every bundled provider module and makes ignored imports indistinguishable from absent
providers. ADR-0028 retains the single resolver while replacing the unvalidated inputs.

### D3 — `Endpoint`, `AgenticEndpoint`, and `APICalling` share one event boundary

The base configuration is a Pydantic model. Unknown constructor keys are moved into `kwargs` before
validation (`lionagi/service/connections/endpoint_config.py`; `EndpointConfig`):

```python
class EndpointConfig(BaseModel):
    name: str
    provider: str
    base_url: str | None = None
    endpoint: str
    endpoint_params: list[str] | None = None
    method: str = "POST"
    params: dict[str, str] = Field(default_factory=dict)
    content_type: str | None = "application/json"
    auth_type: Literal["bearer", "x-api-key", "none"] = "bearer"
    default_headers: dict = {}
    request_options: type[BaseModel] | None = None
    api_key: str | SecretStr | None = Field(None, exclude=True)
    timeout: int = 300
    max_retries: int = 3
    openai_compatible: bool = False
    requires_tokens: bool = False
    context_window: int | None = None
    kwargs: dict = Field(default_factory=dict)
    client_kwargs: dict = Field(default_factory=dict)
    allow_local_network: bool = False
    serialize_by_alias: bool = False
```

The generic method boundary is (`lionagi/service/connections/endpoint.py`; `Endpoint`):

```python
class Endpoint:
    is_cli: ClassVar[bool] = False
    transport_arg_keys: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self,
        config: dict | EndpointConfig | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        retry_config: RetryConfig | None = None,
        **kwargs,
    ): ...

    def create_payload(
        self,
        request: dict | BaseModel,
        extra_headers: dict | None = None,
        **kwargs,
    ): ...  # unannotated in source; returns (payload, headers)

    async def call(
        self,
        request: dict | BaseModel,
        cache_control: bool = False,
        skip_payload_creation: bool = False,
        **kwargs,
    ): ...

    async def stream(
        self,
        request: dict | BaseModel,
        extra_headers: dict | None = None,
        **kwargs,
    ): ...
```

Agentic endpoints reuse the config and event interface but block the base HTTP helpers
(`lionagi/service/connections/agentic_endpoint.py`; `AgenticEndpoint`):

```python
class AgenticEndpoint(Endpoint):
    is_cli: ClassVar[bool] = True
    DEFAULT_CONCURRENCY_LIMIT: ClassVar[int] = 3
    DEFAULT_QUEUE_CAPACITY: ClassVar[int] = 10

    def __init__(self, config: dict | EndpointConfig = None, **kwargs): ...
    @property
    def provider_session_id(self) -> str | None: ...
    @property
    def session_id(self) -> str | None: ...
```

`APICalling` is the Pydantic event envelope
(`lionagi/service/connections/api_calling.py`; `APICalling`):

```python
class APICalling(HookedEvent):
    endpoint: Endpoint = Field(..., exclude=True)
    payload: dict
    headers: dict = Field(default_factory=dict, exclude=True)
    call_kwargs: dict = Field(default_factory=dict, exclude=True)
    cache_control: bool = Field(default=False, exclude=True)
    include_token_usage_to_model: bool = Field(default=False, exclude=True)

    @property
    def required_tokens(self) -> int | None: ...
    async def _core_invoke(self): ...
    async def _core_stream(self): ...
```

All endpoint streams project to this dataclass
(`lionagi/service/types/stream_chunk.py`; `StreamChunk`):

```python
ChunkType = Literal[
    "system", "thinking", "text", "tool_use",
    "tool_result", "result", "error",
]

@dataclass(slots=True)
class StreamChunk:
    type: ChunkType
    content: str | None = None
    tool_name: str | None = None
    tool_id: str | None = None
    tool_input: dict[str, Any] | None = None
    tool_output: Any | None = None
    is_error: bool = False
    is_delta: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)
```

**Exact payload and execution semantics**

- **Configuration input.** A dict is validated as `EndpointConfig`; an existing config is deep
  copied and updated; `None` requires class-bound `_ENDPOINT_META`. Any other type raises
  `ValueError`.
- **Unknown config keys.** The pre-validator moves unknown keys into `EndpointConfig.kwargs`. These
  keys become provider request defaults during `create_payload()`. This is why a misspelled control
  field can cross into provider data.
- **Request schema.** With `request_options`, payload keys are filtered to model fields and the model
  validates them. Alias serialization returns a validated `model_dump`; otherwise the original
  filtered values are returned after validation. Without a schema, a fixed list of LionAGI control
  keys is removed and other values pass through.
- **Headers and keys.** `HeaderFactory` constructs bearer, x-api-key, or no-auth headers. API key
  config accepts a secret, settings key, environment key, literal, or special local/testing value;
  it is excluded from serialization.
- **URL and SSRF.** `full_url` is base plus endpoint, with format parameters when declared. Both
  call and stream assert that the hostname is safe unless `allow_local_network=True`.
- **One-shot HTTP status.** Status 200 returns JSON. Status 429 and status 500 or above are retryable
  transport failures. Other non-200 statuses are wrapped in an internal non-retryable sentinel so the
  retry layer gives up immediately. Only the native path (no explicit `RetryConfig`) unwraps the
  sentinel and re-raises the original `APIClientError`; with an explicit `RetryConfig`
  the sentinel is neither excluded by default (`RetryConfig.exclude_exceptions` defaults empty) nor
  unwrapped, so the caller sees the internal sentinel exception rather than the original — a
  current-behavior asymmetry, recorded as-is.
- **One-shot resilience.** An explicit `RetryConfig` wraps `_call`; an explicit circuit breaker
  wraps the resulting attempt function when caching is off. With no `RetryConfig`, native HTTPX
  retry uses `EndpointConfig.max_retries` as a total-attempt cap. Cached calls apply the same chosen
  wrappers inside the cached function.
- **HTTP stream.** `stream()` creates a payload then calls `_stream_http()` directly. It applies
  neither the endpoint retry config nor the circuit breaker. The transport sets `stream=True`,
  requires status 200, parses SSE framing and plain JSON lines, ignores comments and SSE metadata,
  recognizes `[DONE]`, and maps unrecognized JSON objects to a `system` chunk containing raw data.
- **Agentic transport.** `AgenticEndpoint` raises `NotImplementedError` from session, HTTP call,
  and HTTP stream helpers. Concrete adapters override `_call()` and/or `stream()`.
- **Token estimation.** `APICalling.required_tokens` returns `None` when the endpoint does not
  require tokens. Otherwise it estimates messages, Responses-style input, or embedding input. A
  caller-requested usage annotation is appended to the final message before dispatch.
- **Event state.** `Event` begins `PENDING`, becomes `PROCESSING`, and terminalizes as `COMPLETED`,
  `FAILED`, or `CANCELLED`; `SKIPPED` and `ABORTED` are also terminal states. Terminal transitions
  set a lazily created completion event. Ordinary exceptions from event invoke/stream are captured
  on the event and are not re-raised by `Event`; `BaseException` marks cancellation and is re-raised.
- **Hook order.** `HookedEvent` runs pre-invocation, core work, then post-invocation. A one-shot post
  hook runs even after core failure but cannot replace that core failure. A post-stream hook runs
  only after normal stream exhaustion; once data has been sent, its failure is logged rather than
  re-raised.
- **Empty stream.** A transport that produces no chunks and no exception reaches normal EOF and the
  event becomes `COMPLETED`; the generic layer does not require a result chunk.

The shipped resilience values are:

| Value | Meaning | Recorded rationale |
|-------|---------|--------------------|
| `EndpointConfig.max_retries=3` | Native HTTP path makes at most three total attempts. | Inherited; no numeric rationale is recorded. |
| `RetryConfig.max_retries=3` | Explicit retry path makes one initial attempt plus three retries. | Inherited; the different interpretation is current behavior. |
| Backoff `1s`, cap `60s`, factor `2.0`, jitter `0.2` | Defaults in `RetryConfig`/`retry_with_backoff`. | Exponential jitter is intentional; exact values are inherited. |
| Native HTTP jitter `0.5` | Used when no explicit `RetryConfig` exists. | Inherited; no reason for differing from `0.2` is recorded. |
| Circuit threshold `5`, recovery `30s`, half-open probes `1` | Default circuit transition policy. | Pattern intent is clear; exact values are inherited. |

**Why this way.** A stable event and chunk boundary lets operations consume both transport families
without vendor selection logic. HTTP security and response framing benefit from one implementation.
Agentic transports cannot safely share HTTP session or cancellation mechanics, so inheritance is
limited to configuration, event, and normalized output. The current `is_cli=True` marker on every
agentic endpoint is an overloaded routing signal; ADR-0030 names the capability split.

### D4 — Provider adapters own vendor request and event grammar

The package boundary is:

```text
lionagi/service/
├── imodel.py                         facade and session ownership
├── manager.py                        named facade lifecycle
├── rate_limited_processor.py         current admission/executor
├── resilience.py                     generic retry and circuit policy
└── connections/
    ├── registry.py                   selection authority and metadata
    ├── endpoint_config.py            generic endpoint configuration
    ├── endpoint.py                   generic HTTP transport/projection
    ├── agentic_endpoint.py           non-HTTP base
    └── api_calling.py                event boundary

lionagi/providers/
├── <vendor>/_config.py               provider identity and endpoint tuples
├── <vendor>/<endpoint>.py            request models and adapter behavior
├── _cli_subprocess.py                shared subprocess mechanics
├── _agentic_handlers.py              shared runtime callback handling
└── _provider_errors.py               provider error classification
```

Provider declarations currently use four-to-seven-position enum tuples
(`lionagi/service/connections/provider_config.py`; `ProviderConfig`):

```python
(
    endpoint_path,       # index 0
    aliases,             # index 1
    endpoint_type,       # index 2
    request_options,     # index 3, optional; type or LazyType
    base_url,            # index 4, optional
    auth_type,           # index 5, optional
    content_type,        # index 6, optional; default application/json
)
```

`LazyType("module:Class")` defers request-model import and caches the resolved type. Each enum class
adds `_PROVIDER`, `_PROVIDER_ALIASES`, and optionally `_API_KEY_ENV`; its member's `.register`
decorator forwards named values into the generic registry.

**Exact ownership semantics**

- API providers own their Pydantic request models, metadata tuples, any provider header additions,
  payload remapping, multipart transport arguments, and response normalization.
- Subprocess providers own command grammars, model defaults, permission modes, event parsers, UX
  callbacks, and session synthesis. Shared NDJSON/process mechanics remain generic only where at
  least two adapters use them.
- In-process and remote agent adapters own their request objects and agent/network calls while still
  yielding `StreamChunk`.
- `lionagi/service/providers.py` was a second vendor-identity table for model aliases, effort
  mapping, fast mode, bypass, and safety kwargs. Those tables and `parse_model_spec()` now live in
  `lionhub.providers.model_spec` (ADR-0136 Amendment 8); the core file keeps the effort-suffix
  grammar, and the effort kwarg comes from the endpoint class's `effort_kwarg`.
- A provider adapter depends on the service registry decorator and base endpoint. Conversely the
  service registry imports a fixed list of provider modules at runtime. This is a real two-way
  package dependency, not full dependency inversion.
- Provider-specific failures may arrive as raised exceptions, error chunks, or a final session with
  `is_error`; the generic base does not currently enforce one adapter conformance contract.

**Why this way.** Request and event grammars change with provider releases and are easiest to test
beside their fixtures. Pulling those grammars into `Endpoint` would make the generic transport
select vendors. Conversely, leaving subprocess framing, SSRF checks, or error taxonomy duplicated
would cause security and cleanup drift. The boundary therefore centralizes mechanics, not vendor
meaning. ADR-0028 removes generic ownership of the bootstrap/vendor tables, and ADR-0030 tightens
the shared agentic output and cleanup contract.

### Proposed amendment to D3 and D4 — HTTP response and retry observations

**Status: Proposed.** A reader of an `APICalling` event can distinguish a first-send success
from a success after overload and find the provider's request ID. This amendment changes only
what the existing `metadata` mapping records. Preserve the public signatures, response body,
return types, exceptions, retry and circuit decisions, billing, usage and cache behavior.

**One row per send.** Start a row when the HTTP client is asked to send the request or open
the stream. A response with status 429 followed by a successful retry might leave this fragment.

```json
{
  "http_attempts": [
    {
      "status": 429,
      "exception": null,
      "response_headers": {"retry-after": "1"},
      "delay_ms": 1013
    },
    {
      "status": 200,
      "exception": null,
      "response_headers": {"request-id": "req_example"},
      "delay_ms": null
    }
  ],
  "http_attempts_dropped": 0
}
```

Keep the latest 32 rows in send order. Before appending a 33rd row, drop the oldest and
increment `http_attempts_dropped`. Its value is the exact number removed, including zero.
Bound storage as each send starts, including during repeated failures. A fresh dispatch on
the same object starts a new history. Omit both keys when no supported send starts. On an old
record or an unsupported transport, absence leaves the number of attempts unknown.

- `status` is the integer HTTP status as soon as the response is available. Keep it through
  parse failure, error wrapping and stream failure. Before a response it is null.
- `exception` is null unless a transport exception prevents a response. Record only its
  unqualified class name, at most 64 ASCII identifier characters. Omit the name if invalid.
  Keep cancellation distinct from transport failure and let it propagate unchanged.
- `response_headers` is the projection below, empty when no allowed value was observed.
- `delay_ms` measures **only the completed retry sleep**. Read a monotonic clock immediately
  before and after the sleep in the canonical retry loop. Use whole elapsed milliseconds,
  rounded down. A measured zero is valid. Exclude error processing, response parsing, queue
  waits and time spent preparing the next send. Never copy the requested delay, a header
  value or a backoff calculation. Associate the measurement with the preceding row only
  when that retry actually starts a send. The last row always has null delay, including
  exhaustion, interrupted waits and refusal before another send. A missing measurement
  stays null.

**Response header projection.** Use only these fixed sets on their named providers and
endpoints. Each combination in the table names a complete header. A prefix match never
qualifies another field.

| Endpoint | Individual names | Exact combinations |
| --- | --- | --- |
| Anthropic Messages | [`request-id`](https://platform.claude.com/docs/en/api/errors), `retry-after` | [`anthropic-ratelimit-`](https://platform.claude.com/docs/en/api/rate-limits) + one of `requests`, `tokens`, `input-tokens`, `output-tokens` + one of `-limit`, `-remaining`, `-reset` |
| OpenAI Chat and Responses | [`x-request-id`](https://developers.openai.com/api/reference/overview/), `retry-after` | [`x-ratelimit-`](https://developers.openai.com/api/docs/guides/rate-limits/) + one of `limit-`, `remaining-`, `reset-` + one of `requests`, `tokens`, `project-tokens` |
| Other supported HTTP routes | None | None |

Compare ASCII names case-insensitively and emit lowercase keys. Drop a duplicated name in
full, even across case variants. Accept only nonempty printable ASCII values of at most 128
bytes. Drop oversized or malformed values whole. IDs use letters, digits, dots, underscores
and hyphens. Counts use decimal digits. Accept decimal seconds or an HTTP date for
`retry-after`, a UTC timestamp for Anthropic resets and a duration for OpenAI resets.
Missing or unreadable headers leave no evidence for the affected fields.

For OpenAI resets accept a nonempty sequence of unsigned decimal integers
in ASCII, each immediately followed by its unit. Use each unit at most once
in descending order of size. The units are `h` (hours), `m` (minutes),
`s` (seconds) and `ms` (milliseconds). Read `ms` as one unit. Match the entire
value with no spaces, signs or fractions. Keep the original duration string.
This projection accepts a subset of possible provider values.

Project response fields before error translation or body parsing. Never copy any field
from request headers, or from response headers outside the table, including authorization,
cookie, set-cookie and key headers. Exclude raw header collections, bodies, URLs, exception
text and request fields from these observations.

Drop a projected field if its value contains any credential the client sent on that
request, wherever it appeared. Compare every nonempty credential, even one byte, as an
exact, case-sensitive byte substring. Include credentials in headers, URL user information,
path segments, query parameters and request body fields. Include repeated values, individual
secret components and both the credential and its encoding as sent. For headers include
each `Authorization` and `Proxy-Authorization` value and its credential without the scheme,
every provider or custom API key value, each `Cookie` value and each individual cookie
value without its name or surrounding quotes.

Compare in process. Never store or log the comparison material. If the client cannot
enumerate all credentials sent or the comparison cannot be made, omit the projection
for that send.

This check cannot identify a credential the client did not send or reliably detect
partial or transformed echoes. Treat the observations as sensitive.

**Ownership.** The event owns one private observation for the invocation. Bind it to the
actual call and endpoint, independently of whether a CLI usage collector exists. Scope stream
advances and close separately, restoring the previous context before yielding to the caller.
The transport records each client send once, including routed Messages and delegated base
paths. The existing retry loop supplies only the measured sleep of the corresponding retry.
Keep the loop independent of provider and event types. Do not send observation state through
request arguments, cache keys or shared endpoint fields. Publish before event logging on
success or unwind. Ignore later updates. Observation failure cannot change the call.

Cache hits, refusals before dispatch, open circuits, independent account probes and cancelled
work that never reached a send produce no rows. A cache miss records the sends of the caller
that performed them. Start no extra request, wait, retry or random draw.

**Acceptance.** Exercise a single success, 429 then 200, exhausted 503s, a transport failure
then success, a non-retryable error, invalid JSON, interleaved streams, early close, a nested
call and concurrent calls on one endpoint. Cover native and explicit retry, routed and
ordinary Messages, a cache hit and miss, a refusal and cancellation during sleep. Set a test
clock so the requested wait, actual sleep and total gap between sends all differ. Verify only
the measured sleep appears. Check the exact surviving rows and dropped counts at 32, 33 and
65 sends. On each provider put unique markers only in the excluded authorization, cookie,
set-cookie and key headers. Verify that the serialized observation contains none of those
names or markers. Echo a synthetic key sent on the request as the entire request ID,
then inside an otherwise valid ID. In both cases drop the ID and retain unrelated allowed
fields. Repeat with the token from an authorization header and a single value from a
multi-cookie header, including a one-byte value. Send a key only in a URL query parameter
and echo it inside a valid request ID. Drop that ID. Check that a later send with different
credentials uses its own comparison. Include unknown names, wrong providers, duplicate
case variants, oversized and malformed values.
For OpenAI resets retain `1s`, `6m0s`, `250ms` and `1h2m3s4ms`.
Drop `1`, `1.5s`, `-1s`, `1S`, `1 s`, `1s2s`, `1s1m` and `1s!` in full.
Read a legacy record and round-trip a new one. Compare response, exception,
retry count, usage, cache, cost and event count with observation disabled.

## Consequences

- API, subprocess, in-process, and remote-agent providers share one public `iModel` facade and one
  `APICalling`/`StreamChunk` event model. Existing public `iModel`, `Endpoint`, `AgenticEndpoint`,
  `APICalling`, and `StreamChunk` names remain stable.
- Provider selection and construction are inspectable at one resolver. A new provider must still
  coordinate its local registration with the generic bootstrap list and, where model aliases or
  effort behavior apply, the tables in `lionhub.providers.model_spec`; an effort suffix needs only the
  endpoint class's `effort_kwarg`.
- HTTP adapters inherit one SSRF and transport implementation. Agentic adapters cannot accidentally
  use the HTTP helpers because those helpers fail explicitly.
- Reversing D1 would require changing Branch, operation, serialization, and lifecycle call sites;
  it is high cost. Replacing D2's registration mechanism is medium cost if `match_endpoint()` remains
  the facade. Splitting D3's event model is high cost because operations consume `APICalling` and
  `StreamChunk`. Moving a vendor grammar under service is mechanically easy but raises ongoing
  coupling.
- Maintainers must know that `queue_capacity` is not a physical queue limit, `stream()` bypasses
  rate/token permission, `invoke()` may return a non-terminal event after ten seconds, and HTTP
  stream setup does not use retry/circuit policy. ADR-0029 exists because these are one lifecycle
  problem, not independent tuning defects.
- The resolver can silently hide an unavailable or mistyped adapter behind a generic endpoint.
  Catalog failure becomes visible only when a later call is misrouted or fails.

## Current-vs-ideal delta

| # | Delta | Size | Issue |
|---|-------|------|-------|
| 1 | ~~Replace positional provider declarations with typed authoring records; canonicalize and validate every provider, endpoint, and alias key; report failed bundled imports; and require explicit opt-in for generic OpenAI-compatible fallback, with compatibility coverage for existing custom-provider callers.~~ **Resolved** -- canonicalization/collision checks, failed-import diagnostics, and explicit-opt-in fallback (`openai_compatible=True` / deprecated `base_url=`) landed; a registered provider is never routed to the fallback for an unmatched endpoint. | M | #2026 |
| 2 | Route `invoke()` and `stream()` through one bounded admission lifecycle that applies request, token, and concurrency limits before provider work; propagate one deadline through queueing, retries, and transport; and prove that cancellation leaves no queued or active orphan. | L | (filled at issue-open time) |
| 3 | Apply retry and circuit policy to HTTP stream establishment before the first emitted chunk, prohibit automatic replay after output begins, and add tests for pre-first-byte failure, mid-stream failure, normal EOF, and caller cancellation. | M | (filled at issue-open time) |
| 4 | Publish an agentic-adapter conformance contract for request construction, normalized chunks, error classification, resume identifiers, and transport cleanup; run it against every subprocess, in-process, and remote adapter while retaining vendor parsers beside their vendors. | M | (filled at issue-open time) |
| 5 | Move named-vendor identity, effort, bypass, and safety tables out of generic service ownership while preserving `parse_model_spec()` as a compatibility facade and testing every existing provider alias. | M | (filled at issue-open time) |
| 6 | Freeze neutral interfaces for token estimation and MCP client security, then move them below protocol callers with compatibility re-exports and unchanged action-layer tool-registration behavior. | M | (filled at issue-open time) |

## Alternatives considered

### Direct provider construction as the public API

Callers could import `OpenaiChatEndpoint`, `CodexCLIEndpoint`, or another concrete class and manage
it directly. This would make provider behavior explicit and remove one lookup. It lost because each
caller would then need to reproduce provider/model parsing, API-key restoration, executor creation,
hook attachment, transport-argument separation, session resume, copy, serialization, and close.
Those responsibilities already converge in `iModel`; duplicating them would create behaviorally
different clients for the same provider.

### Separate executor-provider registry

A second registry could select executor implementations independently of endpoints. It would make
transport scheduling replaceable. It lost because the live endpoint registry already resolves both
HTTP and agentic endpoint families, and each `iModel` already owns its executor. A second string
authority would need collision, alias, fallback, and lifecycle rules while still depending on the
endpoint selection result.

### One concrete endpoint class for every transport

One class could branch internally on provider or transport type. That would reduce the number of
base classes. It lost because HTTP sessions/status/retry and subprocess/process-group cleanup have
incompatible resource and cancellation mechanics. The current `AgenticEndpoint` makes accidental
HTTP use fail immediately while retaining the shared event/config boundary.

### Put all provider schemas and event parsers in `service/connections`

This would make the full catalog visible from one directory and remove provider-to-service
registration imports. It lost because generic service code would then own vendor releases, flags,
event grammars, and fixtures. Provider-local request models and parsers are the evidence-bearing
units; only generic transport and normalized output belong in service.

### Resolve by direct import path instead of a registry

Callers could pass `module:Class` and bypass aliases and bootstrap. That would support arbitrary
extensions without a central list. It lost for the primary API because model specs and public aliases
would become Python package paths, provider availability could not be inspected uniformly, and every
caller would become responsible for validating the imported type. A validated catalog can accept
declarative external inventory later without changing the resolver facade.

### Make resolution strict immediately

Unknown providers and endpoints could have raised from the first registry version. That would have
made typos visible. It was not the shape the code grew: the generic fallback supports custom
OpenAI-compatible services, and single-endpoint aliases were treated permissively. ADR-0028 keeps
that use case but makes compatibility an explicit selection mode with a staged migration.

## Notes

This ADR records current behavior, including the permissive fallback, first-match alias resolution,
positional provider declarations, and different `invoke()`/`stream()` scheduling paths. It does not
endorse them as target contracts. The principal source anchors are `lionagi/service/imodel.py`,
`lionagi/service/manager.py`, `lionagi/service/rate_limited_processor.py`,
`lionagi/service/connections/{registry,provider_config,endpoint_config,endpoint,agentic_endpoint,api_calling}.py`,
`lionagi/protocols/generic/{event,processor}.py`, and the provider modules under
`lionagi/providers/`.
