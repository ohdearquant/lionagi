"""`iModel`, the way to name a model (ADR-0158 D6).

An `iModel` describes a model: its provider, its name, where its key comes from and the options of its
requests. It is resolved through the catalog of `lionagi.backends` when it is made, so a wrong name
fails there. It calls nothing itself: a Branch asks it for a backend and runs that.
"""

from __future__ import annotations

import os
import re
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from pydantic import SecretStr

from lionagi.backends._headers import merged
from lionagi.backends._transport import _in_the_clear
from lionagi.backends.anthropic import Anthropic
from lionagi.backends.catalog import CATALOG, CatalogError
from lionagi.backends.credentials import (
    CredentialError,
    CredentialProvider,
    Environment,
    Key,
    _Default,
)
from lionagi.backends.openrouter import ChatCompletions
from lionagi.runtime.spec import Spec

from ._slots import Slots

if TYPE_CHECKING:
    from lionagi.runtime.actor import Actor

__all__ = ("iModel",)

# the command-line agents, by every name lionagi 1.x took for them
_COMMAND_LINE = {
    "claude_code": "claude_code",
    "claude-code": "claude_code",
    "claude": "claude_code",
    "codex": "codex",
    "openai-codex": "codex",
}
# as in 1.x: an agent's calls in flight at once unless `concurrency_limit` says otherwise, and the seconds
# a call may take unless `timeout` does
_COMMAND_LINE_CALLS = 3
_COMMAND_LINE_TIMEOUT, _TIMEOUT = 3600.0, 600.0
# a command-line agent's model may end in an effort, as in `gpt-6-luna-high`
_EFFORT = re.compile(r"(.+?)-(none|minimal|low|medium|high|xhigh|max|ultra)", re.IGNORECASE)

_WEB = "use the web tools of lionagi.handlers"
_NOT_CARRIED = {
    **dict.fromkeys(("brave", "exa", "firecrawl", "jina", "searxng", "tavily"), _WEB),
    **dict.fromkeys(
        ("gemini_code", "gemini-code", "gemini_cli", "gemini-cli"), "lionagi 1.x runs it"
    ),
    **dict.fromkeys(("pi", "pi-code", "pi_code"), "lionagi 1.x runs it"),
}
_HOOKS = "use `before`, `after` and `on` of a Session"
_LIMITS = "the backend waits as the provider's limits ask, and concurrency_limit bounds the calls"
_TIME = "a call has one time limit, the `timeout` of the model"
_REMOVED = {
    "hook_registry": _HOOKS,
    "exit_hook": _HOOKS,
    "streaming_process_func": "`Branch.run(..., parts=True)` gives an answer as it is written",
    "queue_capacity": _LIMITS,
    "capacity_refresh_time": _LIMITS,
    "interval": _LIMITS,
    "limit_requests": _LIMITS,
    "limit_tokens": _LIMITS,
    "provider_catalog": "give the Branch a backend as its chat_model",
    "liveness_timeout": _TIME,
    "idle_timeout": _TIME,
    "allow_local_network": "leave it out, an address of the local network is taken as any other",
    "retry_config": "the backend tries again by itself, as often as `retries` says",
    "circuit_breaker": "the backend tries again by itself, as often as `retries` says",
}
# what 1.x takes for one of these that is left out, so a caller who writes it out asks for nothing
_LEFT_OUT = {"exit_hook": False, "capacity_refresh_time": 60, "cache_control": False}
# settings of a 1.x connection. None is a field of a request, so none is sent to a provider as one
_CONNECTION = frozenset(
    (
        "api_key_env",
        "auth_type",
        "client_kwargs",
        "content_type",
        "context_window",
        "endpoint_params",
        "idempotent_retries",
        "kwargs",
        "method",
        "params",
        "request_options",
        "requires_tokens",
        "serialize_by_alias",
        "transport_type",
    )
)
# the fields of a backend that are not a caller's to set as an option
_BACKENDS_OWN = frozenset(
    ("calls", "credentials", "extra", "limit_field", "max_input_tokens", "routing", "url")
)
# options that belong to the machine a model runs on: never written out, and never read from a description
_LOCAL = frozenset(("cli", "env", "home"))
# a provider's own name for something each backend has a setting for
_ALIASES = {
    "default_headers": "headers",
    "extra_headers": "headers",
    "max_completion_tokens": "max_tokens",
    "max_output_tokens": "max_tokens",
    "max_retries": "retries",
    "stop_sequences": "stop",
}
_HEADERS = ("headers", "extra_headers", "default_headers")


@dataclass(frozen=True)
class _Given:
    """The credential provider of a key passed as text. The key is in no representation."""

    value: str = field(repr=False)

    def __call__(self) -> Key:
        return Key(self.value, source="the api_key given to iModel")


def _held(name: str) -> str | None:
    """A variable's value: the environment's, or else the one in the dotenv files the settings are read
    from, as 1.x reads both."""
    if name in os.environ:
        return os.environ[name]
    from lionagi.config import settings

    return settings.dotenv_value(name)


@dataclass(frozen=True)
class _Variable(Environment):
    """The key in one variable, looked for where `_held` looks, at each call."""

    def __call__(self) -> Key:
        if self.variable in os.environ:
            return super().__call__()
        value = _held(self.variable)
        if not value:
            raise CredentialError(
                f"{self.variable}: not in the environment, nor in a dotenv file lionagi reads"
            )
        return Key(value, source=f"{self.variable} in a dotenv file")


class _Unnamed(_Default, _Variable):
    """A provider's own variable that the program did not name. Its key goes to the server the program
    did name, but not where it can be read on the way."""

    def strays(self, url: str) -> bool:
        return _in_the_clear(url)


_WITHHELD = _Given("")  # what `from_dict` passes for a stored address: send no key


class iModel:  # noqa: N801
    """One model, by name.

    `model` may be `"provider/model"`; with neither a provider nor a prefix the provider is the one the
    settings name, and with no model it is that provider's model there. `api_key` is the key, the name of
    a variable holding it, or a credential provider; left out, it is the provider's own variable. A
    variable is read from the environment, or else from `.secrets.env`, `.env.local` or `.env` in the
    directory the program started in, or `.env` in lionagi's home. `base_url` is another server that
    speaks the provider's protocol, and with `openai_compatible=True` the provider may be any name.

    The server at `base_url` is sent the `api_key` given. With none given it is sent the key in the
    variable of the provider named, such as `OPENAI_API_KEY` for `openai`, when that is set, and nothing
    for a provider lionagi does not know: pass `api_key` when that server has a key of its own. Over plain
    http to another machine that variable is not sent, and the model is refused when it is set.

    Every other keyword is an option of the requests: the backend's own setting where it has one of that
    name, such as `temperature` or `timeout`, and otherwise a field of the request. `headers` is a table
    of headers that go with every request, such as one a gateway asks for.
    """

    def __init__(
        self,
        provider: str | None = None,
        base_url: str | None = None,
        endpoint: str = "chat",
        api_key: str | SecretStr | CredentialProvider | None = None,
        *,
        model: str | None = None,
        max_input_tokens: int | None = None,
        tool_result_max_chars: int | None = None,
        concurrency_limit: int | None = None,
        native_tools: bool = False,
        openai_compatible: bool = False,
        provider_metadata: dict[str, Any] | None = None,
        id: UUID | str | None = None,  # noqa: A002
        created_at: float | None = None,
        **options: Any,
    ) -> None:
        self.id = uuid4() if id is None else UUID(str(id))
        self.created_at = time.time() if created_at is None else float(created_at)
        self.max_input_tokens = _positive("max_input_tokens", max_input_tokens)
        self.tool_result_max_chars = _positive("tool_result_max_chars", tool_result_max_chars, 1024)
        self.native_tools = bool(native_tools)
        self.openai_compatible = bool(openai_compatible)
        self.provider_metadata = dict(provider_metadata or {})
        self.base_url = base_url or None
        self.options = _given_options(options)
        self._credentials = _credentials(api_key)
        # the provider's count of a request's input per token counted here, as its calls report it
        self._input_scale = 1.0

        if not isinstance(endpoint, str):
            raise TypeError(
                "iModel takes the name of an endpoint; give the Branch a backend as its chat_model for "
                "a provider the catalog does not hold"
            )
        self.endpoint = endpoint
        provider, model = _named(provider, model, whole=self.openai_compatible and bool(base_url))
        self._base: Any = None  # the backend with none of the options
        command = _COMMAND_LINE.get(provider.lower())
        if command is not None:
            self.provider = command
            self.model = self._command_line_model(model)
            _split(self._command_line(), self.options)  # a wrong option fails here, not at a chat
        else:
            self.provider, self.model, self._base = self._resolve(provider, model)
            _configured(self._base, self.options)  # and here, so does a wrong value

        limit = _positive("concurrency_limit", concurrency_limit)
        self.concurrency_limit = limit
        if limit is None and self.is_cli:
            limit = _COMMAND_LINE_CALLS
        self._slots = None if limit is None else Slots(limit)

    @property
    def is_cli(self) -> bool:
        """Whether the model is a command-line agent rather than a provider's endpoint."""
        return self.provider in _COMMAND_LINE

    @property
    def model_name(self) -> str:
        return self.model or ""

    def backend(
        self,
        options: Mapping[str, Any] | None = None,
        *,
        specs: Sequence[Spec] = (),
        actor: Actor | None = None,
    ) -> Any:
        """A backend for one run, with a list of calls of its own: the model's options with `options`
        over them, a None taking one back. `specs` are the profile's, offered as the provider's own
        tools when the model was made with `native_tools`. `actor` is whose run it is, when the model may
        act in it: a command-line agent calls the run's commands while it is at work on its turn."""
        if self._base is None:  # made when first needed, since it looks for the agent's program
            self._base = self._command_line()(
                model=self.model, cli=self.options.get("cli"), timeout=_COMMAND_LINE_TIMEOUT
            )
        asked = _given_options(options or {})
        # a call's beside the model's: an empty table adds none, and None takes the model's back
        if asked.get("headers") is not None and self.options.get("headers"):
            asked["headers"] = merged(self.options["headers"], asked["headers"])
        made = replace(_configured(self._base, {**self.options, **asked}), calls=[])
        if actor is not None and self.is_cli:
            of = {f.name: getattr(made, f.name) for f in fields(made) if f.init}
            return self._command_line(acts=True)(**of, actor=actor)
        if self.native_tools and specs:
            made = replace(made, tools=tuple(specs))
        if hasattr(made, "_input_scale"):
            made._input_scale = self._input_scale
        return made

    def learned(self, backend: Any) -> None:
        """Keeps for the next run what a run's backend learned: how the provider counts, and what the
        agent's program is."""
        self._input_scale = max(self._input_scale, getattr(backend, "_input_scale", 1.0))
        if hasattr(backend, "_checked"):
            # what the Codex backend read of its program, and until when it holds
            base: Any = self._base
            base._checked = backend._checked

    async def __aenter__(self) -> iModel:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        """Nothing is held open between calls."""

    def copy(self, share_session: bool = False, share_executor: bool = False) -> iModel:
        """The same description under a new id. With `share_executor` its calls count against this model's
        `concurrency_limit`, and otherwise against one of its own."""
        if share_session:
            raise TypeError(
                "share_session is not in lionagi 2: a command-line agent keeps a session for a run, and "
                "none for a model"
            )
        made = iModel(**self.options, **self._arguments(), api_key=self._credentials)
        # what this one learned of its provider or of the agent's program, which holds for the copy too
        made._base, made._input_scale = self._base, self._input_scale
        if share_executor:
            made._slots = self._slots
        return made

    def to_dict(self) -> dict[str, Any]:
        """The description as plain data. It holds no key, no name of one, and nothing of the machine a
        command-line agent runs on: its program, its home and its environment. Of its headers it holds the
        names, since a value may be a key."""
        data = {"id": str(self.id), "created_at": self.created_at, **self._arguments()}
        options = {k: v for k, v in self.options.items() if k not in _LOCAL}
        if options.get("headers"):
            options["headers"] = sorted(options["headers"])
        return {k: v for k, v in data.items() if v} | {"options": options}

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        base_url: str | None = None,
        api_key: str | SecretStr | CredentialProvider | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> iModel:
        """The model `to_dict` described, here or in lionagi 1.x. `data` chooses no key, no header and no
        program: without `api_key`, or with an empty one, the provider's own variable is read for the provider's
        own address, and a stored `base_url` is sent none. A model that had headers is refused without `headers`."""
        known = _from_1x(data) if isinstance(data.get("endpoint"), Mapping) else dict(data)
        options = dict(known.pop("options", None) or {})
        had = options.pop("headers", None)
        others = {"api_key", *_HEADERS}
        wrong = {*known} - _DESCRIBED | {*options} & (_DESCRIBED | _LOCAL | others)
        if wrong:
            raise ValueError(f"not an iModel's description: it holds {', '.join(sorted(wrong))}")
        if had and headers is None:
            raise ValueError(
                f"the model had headers, whose values are not stored: give headers= with {', '.join(had)}"
            )
        if headers:
            options["headers"] = headers
        if base_url is not None:
            known["base_url"] = base_url
        elif known.get("base_url") and _credentials(api_key) is None:
            api_key = _WITHHELD
        return cls(**{**options, **known}, api_key=api_key)

    def __repr__(self) -> str:
        where = f", base_url={self.base_url!r}" if self.base_url else ""
        return f"iModel(provider={self.provider!r}, model={self.model!r}{where})"

    def _arguments(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in _DESCRIBED - {"id", "created_at"}}

    def _resolve(self, provider: str, model: str | None) -> tuple[str, str, Any]:
        """The provider's own name, the model and the backend, from the catalog or, for another server,
        built at its address."""
        if provider.lower() == "scripted":
            return self._scripted(model)
        provider = _for_endpoint(provider, self.endpoint)
        settings: dict[str, Any] = {
            "max_tokens": None,
            "max_input_tokens": self.max_input_tokens,
            "timeout": _TIMEOUT,
        }
        if self._credentials not in (None, _WITHHELD):
            settings["credentials"] = self._credentials
        try:
            found = CATALOG.provider(provider)
        except CatalogError:
            if not self.base_url:
                if why := _NOT_CARRIED.get(provider.lower()):
                    raise CatalogError(f"{provider!r} is not in lionagi 2: {why}") from None
                raise
            if not self.openai_compatible:
                raise ValueError(
                    f"{provider!r} is no provider the catalog holds: pass openai_compatible=True for a "
                    "server that speaks the OpenAI chat protocol"
                ) from None
            made = ChatCompletions(
                model=_model(provider, model),
                url=_at(self.base_url, ChatCompletions._path),
                routing=False,
                **{"credentials": None, **settings},
            )
        else:
            resolved = CATALOG.resolve(found.key, _model(found.key, model), **settings)
            provider, made = resolved.provider, resolved.backend
            if "credentials" not in settings:  # none given, or one withheld from a stored address
                if provider == "anthropic":
                    _refuse_accounts()
                own = made.credentials
                if isinstance(own, Environment):
                    made = replace(made, credentials=_Unnamed(own.variable, made.url))
            if self.base_url:
                made = self._elsewhere(provider, made)
        return provider, made.model, made

    def _scripted(self, model: str | None) -> tuple[str, str, Any]:
        """The model of a test (`lionagi.testing`), whose answers are those of the option `script` or of
        the file the environment names. It is offered tools as a provider's own, which is where a test
        reads which were."""
        from lionagi.config import settings
        from lionagi.testing._backend import Scripted, ScriptPlayer

        if self.base_url:
            raise ValueError("a scripted model calls no server, so it takes no base_url")
        self.native_tools = True
        player = ScriptPlayer(self.options.pop("script", None))
        if model is None and settings.LIONAGI_CHAT_PROVIDER.lower() == "scripted":
            model = settings.LIONAGI_CHAT_MODEL
        named = {} if model is None else {"model": model}
        made = Scripted(
            **named, max_input_tokens=self.max_input_tokens, timeout=_TIMEOUT, _player=player
        )
        return "scripted", made.model, made

    def _elsewhere(self, provider: str, made: Any) -> Any:
        """A provider's backend at the address given. With no key given it sends the provider's own
        variable when that is set, as 1.x does, and no key when it is not."""
        if type(made) is not ChatCompletions and _server(self.base_url) == _server(made.url):
            self.base_url = None  # the backend knows the path it calls there
            return made
        url = _at(self.base_url, made._path)
        if url == made.url:
            return made
        key = made.credentials
        if provider == "ollama" and key is None and _server(url) == ("https", "ollama.com"):
            key = _Unnamed("OLLAMA_API_KEY", url)  # no other server of Ollama asks for it
        if self._credentials is _WITHHELD:
            key = None
        elif isinstance(key, Environment) and self._credentials is None:
            key = key if _held(key.variable) else None
        if isinstance(key, _Unnamed) and key.strays(url):
            replace(
                made, url=url, credentials=None
            )  # refuses one with a password, which is not shown
            raise ValueError(
                f"the key in {key.variable} would go to {self.base_url} over plain http, where it can be "
                "read on the way: give an https address, or the key for that server as api_key, such as "
                "'not-needed' for one that takes none"
            )
        return replace(made, url=url, credentials=key)

    def _command_line_model(self, model: str | None) -> str | None:
        """The model without its effort, which becomes an option unless one was given."""
        if self.endpoint not in ("chat", "cli", "code", "query_cli"):
            raise ValueError(f"{self.provider} has no endpoint {self.endpoint!r}")
        for name in ("base_url", "max_input_tokens", "native_tools"):
            if getattr(self, name):
                raise ValueError(f"{self.provider} is a command-line agent and takes no {name}")
        if self._credentials is not None:
            raise ValueError(
                f"{self.provider} signs in by itself; a key reaches it in the environment given as env"
            )
        if "reasoning_effort" in self.options:
            self.options.setdefault("effort", self.options.pop("reasoning_effort"))
        if model and "/" not in model and (parts := _EFFORT.fullmatch(model)):
            model = parts[1]
            self.options.setdefault("effort", parts[2].lower())
        return model

    def _command_line(self, *, acts: bool = False) -> type[Any]:
        if self.provider == "codex":
            from lionagi.backends.codex import Codex, CodexSession

            return CodexSession if acts else Codex
        from lionagi.backends.claude_code import ClaudeCode, ClaudeCodeSession

        return ClaudeCodeSession if acts else ClaudeCode


# what `to_dict` writes beside the options
_DESCRIBED = frozenset(
    (
        "base_url",
        "concurrency_limit",
        "created_at",
        "endpoint",
        "id",
        "max_input_tokens",
        "model",
        "native_tools",
        "openai_compatible",
        "provider",
        "provider_metadata",
        "tool_result_max_chars",
    )
)


def _positive(name: str, value: Any, least: int = 1) -> int | None:
    if value is not None and (type(value) is not int or value < least):
        raise ValueError(f"{name} is an integer of {least} or more, or None, not {value!r}")
    return value


def _given_options(options: Mapping[str, Any]) -> dict[str, Any]:
    """The options by the names the backends know them by; one lionagi 2 does not carry is refused."""
    given: dict[str, Any] = {}
    for name, value in options.items():
        if name in _LEFT_OUT and value == _LEFT_OUT[name]:
            continue
        if name in _REMOVED or name in _CONNECTION:
            if value is None:
                continue
            why = _REMOVED.get(name, "it is a setting of a 1.x connection")
            raise TypeError(f"{name} is not an option of a model in lionagi 2: {why}")
        if name in _BACKENDS_OWN:
            raise TypeError(f"{name} is not an option of a request")
        if name == "cache_control" and isinstance(value, bool):
            raise TypeError("cache_control kept replies in lionagi 1.x, and lionagi 2 keeps none")
        name = _ALIASES.get(name, name)
        if value is None and given.get(name) is not None:
            continue  # given by another of its names
        if name == "headers" and value is not None:
            if not isinstance(value, Mapping):
                raise TypeError(
                    f"headers are a mapping of names to values, not {type(value).__name__}"
                )
            value = merged(given.get(name) or {}, value)
        given[name] = value
    return given


def _refuse_accounts() -> None:
    """1.x spread the calls to Anthropic over the accounts this variable lists, each with a budget. Calls
    that would all go to one key instead are refused."""
    if (_held("ANTHROPIC_ACCOUNTS") or "").strip() not in ("", "[]"):
        raise ValueError(
            "ANTHROPIC_ACCOUNTS is set, and lionagi 2 neither spreads calls over accounts nor keeps their "
            "budgets: pass one account's key as api_key, or unset it"
        )


def _credentials(api_key: Any) -> Any:
    """Where the key comes from: a variable by its name, the text itself, or the provider given. The name
    of a provider's own variable is never taken for a key, even when nothing holds it."""
    if isinstance(api_key, SecretStr):
        api_key = api_key.get_secret_value()
    if api_key is None or api_key == "":
        return None
    if isinstance(api_key, str):
        from lionagi.config import AppSettings

        named = api_key in os.environ or (
            api_key.isidentifier()
            and (api_key in AppSettings.model_fields or _held(api_key) is not None)
        )
        return _Variable(api_key) if named else _Given(api_key)
    if not callable(api_key):
        raise TypeError(
            "api_key is a key, the name of a variable holding one, or a function returning a key"
        )
    return api_key


def _named(provider: str | None, model: str | None, *, whole: bool) -> tuple[str, str | None]:
    """The provider and the model asked for. A model's prefix names its provider, except on a server
    the caller gave (`whole`), whose models may have a slash of their own."""
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ValueError(f"a model is named by text, not {model!r}")
    if provider:
        return provider, model
    if whole:
        return "openai_compatible", model
    if model and "/" in model:
        head, _, rest = model.partition("/")
        return head, rest
    from lionagi.config import settings

    return settings.LIONAGI_CHAT_PROVIDER, model


def _model(provider: str, model: str | None) -> str:
    if model is not None:
        return model
    from lionagi.config import settings

    if provider != settings.LIONAGI_CHAT_PROVIDER:
        raise ValueError(f"no model named for {provider}")
    return settings.LIONAGI_CHAT_MODEL


def _for_endpoint(provider: str, endpoint: str) -> str:
    """The catalog's name for a provider's endpoint: OpenAI's Responses endpoint is an entry of its own."""
    if endpoint in ("chat", "chat/completions"):
        return provider
    if provider.lower() in ("openai", "openai_responses") and endpoint in ("response", "responses"):
        return "openai_responses"
    if provider.lower() == "anthropic" and endpoint == "messages":
        return provider
    raise ValueError(f"{provider} has no endpoint {endpoint!r} in lionagi 2, which chats only")


def _at(base_url: str | None, path: str) -> str:
    """The address of the endpoint *path* at a server, which may be given with it."""
    if "?" in str(base_url) or "#" in str(base_url):  # an empty one too
        raise ValueError("base_url is an address with no query and no fragment")
    url = str(base_url).rstrip("/")
    return url if url.endswith(path) else f"{url}{path}"


def _server(url: str | None) -> tuple[str, str]:
    parts = urllib.parse.urlsplit(str(url))
    return parts.scheme.lower(), parts.netloc.lower()


def _from_1x(data: Mapping[str, Any]) -> dict[str, Any]:
    """What lionagi 1.x wrote of a model, as a description. A setting this one does not carry becomes an
    option, and is refused by its name as it is from a caller. The id of an agent's session is left out: each
    call of an agent is given the whole conversation."""
    endpoint = data["endpoint"]
    config, limits = endpoint.get("config") or {}, data.get("processor_config") or {}
    options = dict(config.get("kwargs") or {})
    known = {
        **{name: data.get(name) for name in _DESCRIBED if name in data},
        "provider": config.get("provider"),
        "endpoint": config.get("endpoint") or "chat",
        "model": options.pop("model", None),
        # an agent's is the word "internal"
        "base_url": None if config.get("provider") in _COMMAND_LINE else config.get("base_url"),
        "openai_compatible": bool(config.get("openai_compatible")),
        "concurrency_limit": limits.get("concurrency_limit"),
    }
    # 1.x kept these where the program gave them, with the values of some
    tables = [config.get("default_headers"), *(options.pop(n, None) for n in _HEADERS)]
    headers = {name for table in tables for name in table or ()}
    options |= {
        "timeout": config.get("timeout"),
        # 1.x writes its 3 of every model, and it is no agent's to have
        "retries": None if config.get("max_retries") == 3 else config.get("max_retries"),
        "headers": sorted(k for k in headers if k.lower() != "anthropic-version") or None,
        **{
            name: config.get(name) or None for name in ("params", "client_kwargs", "context_window")
        },
        **{name: endpoint.get(name) for name in ("retry_config", "circuit_breaker")},
        **{name: limits.get(name) for name in ("interval", "limit_requests", "limit_tokens")},
    }
    if known["openai_compatible"] and config.get("auth_type") not in (None, "none", "bearer"):
        options["auth_type"] = config["auth_type"]
    return known | {"options": {k: v for k, v in options.items() if v is not None}}


def _split(backend: Any, options: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The options `backend`, one or the class of one, has a setting for, and the others, which are
    fields of its request. An option of None is one not given."""
    kind = backend if isinstance(backend, type) else type(backend)
    held = {f.name for f in fields(kind) if f.init and f.name[0] != "_"}
    names = held - _BACKENDS_OWN - {"tools"}  # which some requests hold as a field of their own
    if kind is ChatCompletions and not backend.routing:
        names -= {"provider", "reasoning"}  # OpenRouter's settings, any other server's own fields
    others = {name: value for name, value in options.items() if value is not None}
    caching = others.pop("prompt_caching", True)
    own = {name: others.pop(name) for name in names & others.keys()}
    if kind is Anthropic and not caching:
        own["ttl"] = None
    if isinstance(own.get("stop"), str):
        own["stop"] = [own["stop"]]
    if others and "extra" not in held:
        raise TypeError(
            f"{kind.__name__} does not take {', '.join(sorted(others))}; "
            f"it takes {', '.join(sorted(names - {'model'}))}"
        )
    return own, others


def _configured(backend: Any, options: Mapping[str, Any]) -> Any:
    """`backend` with the options it has a setting for set, and the others as fields of its request."""
    own, others = _split(backend, options)
    if others:
        own["extra"] = others
    return replace(backend, **own) if own else backend
