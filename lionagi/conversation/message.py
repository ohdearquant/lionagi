# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The messages of a Branch: what each kind holds and how a model is shown it (ADR-0006)."""

from __future__ import annotations

import marshal
import re
import socket
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, TypeAlias
from urllib.parse import unquote, urlparse
from uuid import UUID
from weakref import WeakKeyDictionary

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    create_model,
    field_serializer,
    field_validator,
)

from lionagi.ln import copy, is_pydantic_model_class, json_dumps, to_dict
from lionagi.ln._ssrf import judged
from lionagi.ln._utils import now_utc, quick_factory
from lionagi.ln.types import DataClass, Enum, ModelConfig

from .element import ID, Element, _is_observable

__all__ = (
    "MESSAGE_FIELDS",
    "ActionRequest",
    "ActionRequestContent",
    "ActionResponse",
    "ActionResponseContent",
    "AssistantResponse",
    "AssistantResponseContent",
    "Instruction",
    "InstructionContent",
    "Message",
    "MessageContent",
    "MessageRole",
    "RoledMessage",
    "SenderRecipient",
    "System",
    "SystemContent",
    "serialize_sender_recipient",
    "validate_image_url",
    "validate_sender_recipient",
)


class MessageRole(str, Enum):
    """Predefined roles for conversation participants or message semantics."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    UNSET = "unset"
    ACTION = "action"


SenderRecipient: TypeAlias = MessageRole | str | UUID
"""Sender/recipient: a UUID, string ID, or MessageRole enum value."""


MESSAGE_FIELDS = ["created_at", "role", "content", "id", "sender", "recipient", "metadata"]


def validate_sender_recipient(value: Any, /) -> SenderRecipient:
    """Normalize a sender/recipient to MessageRole, UUID, or string; raises ValueError if unrecognized."""
    if isinstance(value, MessageRole):
        return value

    if isinstance(value, UUID):
        return value

    if _is_observable(value):
        return value.id

    if value is None:
        return MessageRole.UNSET

    if value in MessageRole.allowed():
        return MessageRole(value)

    # Plain strings (user names, identifiers, etc): try to parse as ID, else keep as-is.
    if isinstance(value, str):
        try:
            return ID.get_id(value)
        except Exception:
            return value

    raise ValueError("Invalid sender or recipient")


def serialize_sender_recipient(value: Any) -> str | None:
    if not value:
        return None
    # Check instance types first before enum membership
    if isinstance(value, Element):
        return str(value.id)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, MessageRole):
        return value.value
    if isinstance(value, str):
        return value
    return str(value)


def _coerce_id_field(data: dict[str, Any], key: str) -> str | None:
    """Return data[key] coerced to str, leaving an absent or falsy value unchanged."""
    val = data.get(key)
    return str(val) if val else val


def _unwrap_action_data(data: dict[str, Any], nested_key: str) -> tuple[str, dict[str, Any]]:
    """Extract function and arguments from data, supporting a legacy nested-key wrapper."""
    inner = data[nested_key] if nested_key in data else data
    return _function_name(inner.get("function", "")), _arguments_of(inner.get("arguments"))


def _function_name(given: Any) -> str:
    if isinstance(given, Callable):
        given = given.__name__
    if hasattr(given, "function"):
        given = given.function
    if not isinstance(given, str):
        raise ValueError("Function must be a string or callable")
    return given


def _arguments_of(given: Any) -> dict[str, Any]:
    """The arguments of one call: a dict, an object with fields, or the JSON text of an object. A list of one of
    these is that one, and an empty one is no argument."""
    why = None
    try:
        read = _one_of(given)
        if isinstance(read, str):
            read = _one_of(to_dict(read, fuzzy_parse=True))
        if read is None:
            return {}
        if isinstance(read, Mapping | BaseModel) or not isinstance(read, Iterable):
            read = read if isinstance(read, dict) else to_dict(read)
    except Exception as e:  # noqa: BLE001  what is no JSON, and an object that does not say what it holds
        read, why = None, e
    if not isinstance(read, dict):
        raise ValueError("Arguments must be a dictionary") from why
    return read


def _one_of(given: Any) -> Any:
    if isinstance(given, list | tuple) and len(given) < 2:
        return given[0] if given else None
    return given


class _Kept(dict):
    """What was rendered of a message. A copy of the message, and one that is saved, begins without it."""

    def __reduce__(self):
        return _Kept, ()


def _rendered_once(message: Message, part: str, shown: Any, render: Callable[[], Any]) -> Any:
    """`render()`, or what it gave the last time this part of the message was shown from the same values.

    `shown` is all that the rendering is made of. Its bytes are compared, so a change in it at any depth is seen.
    Equal values may have other bytes, which costs one more rendering. Only text, numbers, lists, tuples and dicts are
    compared: with anything else in it, such as an object of a class, it is rendered each time."""
    try:
        written = marshal.dumps(shown)
    except ValueError:
        return render()
    kept = message._render_cache.get(part)
    if kept is not None and kept[0] == written:
        return kept[1]
    made = render()
    try:
        if _is_plain(shown):
            message._render_cache[part] = written, made
    except RecursionError:  # it holds itself
        pass
    return made


def _is_plain(value: Any) -> bool:
    if isinstance(value, dict):
        return all(map(_is_plain, value)) and all(map(_is_plain, value.values()))
    if isinstance(value, list | tuple):
        return all(map(_is_plain, value))
    return value is None or type(value) in (str, int, float, bool)


def _own(value: Any) -> Any:
    """The value with its lists and dicts copied, so that a change of the caller's does not reach the message.
    One that holds itself is kept as it is."""
    try:
        return _copied(value)
    except RecursionError:
        return value


def _copied(value: Any) -> Any:
    if isinstance(value, list):
        return [_copied(item) for item in value]
    if isinstance(value, dict):
        return {key: _copied(item) for key, item in value.items()}
    return value


@dataclass(slots=True)
class MessageContent(DataClass):
    """A base class for message content structures."""

    _config: ClassVar[ModelConfig] = ModelConfig(none_as_sentinel=True)
    # What `from_dict` reads beside the fields. None for a class that does not say, whose names are not checked.
    _ALSO_READ: ClassVar[frozenset[str] | None] = None

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, _own(value))

    def __post_init__(self) -> None:
        DataClass.__post_init__(self)
        for name in self.field_names():
            object.__setattr__(self, name, _own(getattr(self, name)))

    @property
    def rendered(self) -> str | list[dict[str, Any]]:
        """What a model is shown of the content: a text, or a list of parts when it has images."""
        raise NotImplementedError("Subclasses must implement rendered property.")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MessageContent:
        """Create an instance from a dictionary."""
        raise NotImplementedError("Subclasses must implement from_dict method.")

    @classmethod
    def _unknown(cls, data: dict[str, Any]) -> list[Any]:
        if (also := cls._ALSO_READ) is None:
            return []
        return [name for name in data if name not in cls.allowed() and name not in also]

    @classmethod
    def _check_names(cls, data: dict[str, Any]) -> None:
        if unknown := cls._unknown(data):
            raise ValueError(
                f"{cls.__name__} has no field {unknown[0]!r}. It has: {', '.join(cls.field_names())}"
            )


def _said(role: Any) -> str:
    return role.value if isinstance(role, MessageRole) else str(role)


class Message(Element):
    """Base class for all messages; subclasses fix their role via _role ClassVar."""

    _role: ClassVar[MessageRole] = MessageRole.UNSET
    _content_type: ClassVar[type] = MessageContent
    _FIELDS_IN_1X: ClassVar[tuple[str, ...]] = ("embedding",)

    content: Any = None
    _render_cache: dict[str, tuple[bytes, Any]] = PrivateAttr(default_factory=quick_factory(_Kept))

    @field_validator("content", mode="before")
    @classmethod
    def _validate_content(cls, v: Any) -> Any:
        t = cls._content_type
        # base Message is a generic envelope (content: Any); only roled subclasses coerce
        if t is MessageContent:
            return v
        if v is None:
            return t()
        if isinstance(v, dict):
            return t.from_dict(v)
        if isinstance(v, t):
            return v
        raise TypeError(f"content must be dict or {t.__name__} instance")

    @field_serializer("content")
    def _serialize_content(self, value: Any) -> Any:
        if isinstance(value, Element):
            return value.to_dict()
        if isinstance(value, BaseModel):
            return value.model_dump()
        if isinstance(value, DataClass):
            return value.to_dict(exclude=value._config.serialize_exclude or None)
        return value

    def __init__(self, **kwargs):
        if (role := kwargs.pop("role", None)) is not None and _said(role) != _said(self._role):
            raise ValueError(
                f"{type(self).__name__} has the role {_said(self._role)!r}, not {_said(role)!r}. The class of a "
                "message says its role: Instruction is the user's, AssistantResponse the assistant's and System "
                "the system's."
            )
        # Older recordings serialized the unused template slot as null.
        if kwargs.get("template", ...) is None and "template" not in type(self).model_fields:
            kwargs.pop("template")
        super().__init__(**kwargs)

    @classmethod
    def _without_1x_fields(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Names of the content that only an early 1.x had are in the metadata too, under `content_1x`."""
        data = super()._without_1x_fields(data)
        content = data.get("content")
        if isinstance(content, dict) and (names := cls._content_type._unknown(content)):
            data["content"] = {k: v for k, v in content.items() if k not in names}
            data["metadata"] = metadata = dict(data.get("metadata") or {})
            key = "content_1x"
            while key in metadata:
                key += "_1x"
            metadata[key] = {name: content[name] for name in names}
        return data

    sender: SenderRecipient | None = MessageRole.UNSET
    recipient: SenderRecipient | None = MessageRole.UNSET
    channel: str | None = Field(
        None, description="Optional namespace for message grouping/filtering"
    )

    @property
    def role(self) -> MessageRole:
        return self.__class__._role

    @field_serializer("sender", "recipient")
    def _serialize_sender_recipient(self, value: SenderRecipient) -> str:
        return serialize_sender_recipient(value)

    @field_validator("sender", "recipient")
    def _validate_sender_recipient(cls, v):
        if v is None:
            return None
        return validate_sender_recipient(v)

    def model_dump(self, **kw):
        d = super().model_dump(**kw)
        d["role"] = _said(self.role)
        return d

    @property
    def chat_msg(self) -> dict[str, Any]:
        """The message as a provider's chat payload has it."""
        return {"role": _said(self.role), "content": self.rendered}

    @property
    def rendered(self) -> str | list[dict[str, Any]]:
        """What a model is shown of the message: `content.rendered`, or the text of a content that has none."""
        if hasattr(self.content, "rendered"):
            return self.content.rendered
        return str(self.content) if self.content is not None else ""

    def update(self, sender=None, recipient=None, **fields):
        """Gives the message another sender or recipient, unless it is None, and its content new values of `fields`."""
        if sender:
            self.sender = validate_sender_recipient(sender)
        if recipient:
            self.recipient = validate_sender_recipient(recipient)
        if fields:
            content = self.content
            if not isinstance(content, MessageContent):
                raise TypeError(
                    f"a content of type {type(content).__name__} has no fields: set `content` itself"
                )
            self.content = type(content).from_dict(content._field_state() | fields)

    def clone(self) -> Message:
        """Create a clone with a new ID but reference to original."""
        data = self.to_dict()
        original_id = data.pop("id")
        data.pop("created_at")
        data.pop("role", None)

        cloned = type(self).from_dict(data)
        cloned.metadata["clone_from"] = str(original_id)
        if isinstance(self.content, MessageContent):  # with what is not written, such as a class
            cloned.content = self.content.with_updates()
        return cloned


RoledMessage = Message


def _is_local(host: str) -> bool:
    """Whether `host` is an address that is not public, in any spelling, or a name of this machine. No name is
    looked up: whoever fetches the image does that."""
    host = host.rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        host = socket.inet_ntoa(
            socket.inet_aton(host)
        )  # reads 127.1, 0x7f.0.0.1 and 2130706433 too
    except OSError:
        pass
    try:
        return not judged(host)[1]
    except ValueError:  # a name
        return False


def validate_image_url(url: str) -> None:
    """Validate image URL; raises ValueError for null bytes, non-http(s) schemes, missing domain, or an address that is not public."""
    if not url or not isinstance(url, str):
        raise ValueError(f"Image URL must be non-empty string, got: {type(url).__name__}")

    if "\x00" in url:
        raise ValueError("Image URL contains null byte - potential path truncation attack")
    if "%00" in url.lower():
        raise ValueError(
            "Image URL contains percent-encoded null byte (%00) - potential path truncation attack"
        )

    try:
        # %31 is 1, a fullwidth digit or letter is the plain one, 。 is a dot. A backslash is a slash to a
        # browser and a character of the user's name to other clients, so the host may be either of two
        parsed = urlparse(url)
        hosts = [
            unquote(read.hostname or "").encode("idna").decode().lower()
            for read in (parsed, urlparse(url.replace("\\", "/")))
        ]
    except Exception as e:
        raise ValueError(f"Malformed image URL '{url}': {e}") from e

    if parsed.scheme not in ("http", "https"):
        raise ValueError(
            f"Image URL must use http:// or https:// scheme, got: {parsed.scheme}://"
            f"\nRejected URL: {url}"
            f"\nReason: Disallowed schemes (file://, javascript://, data://) pose "
            f"security risks (local file access, XSS, DoS)"
        )

    if not all(hosts):
        raise ValueError(f"Image URL missing domain: {url}")

    if local := next(filter(_is_local, hosts), None):
        raise ValueError(
            f"Image URL host {local!r} is not allowed: it is a private, loopback, or "
            f"link-local address (SSRF risk).\nRejected URL: {url}"
        )


@dataclass(slots=True)
class SystemContent(MessageContent):
    """Content for system messages with optional datetime prefix."""

    _ALSO_READ: ClassVar[frozenset[str]] = frozenset()

    system_message: str = "You are a helpful AI assistant. Let's think step by step."
    system_datetime: str | None = None

    def __post_init__(self) -> None:
        MessageContent.__post_init__(self)
        if not isinstance(self.system_message, str):
            raise TypeError(f"a system message is a text, not {type(self.system_message).__name__}")

    @property
    def rendered(self) -> str:
        """Render system message, prepending datetime if set."""
        parts = []
        if self.system_datetime:
            parts.append(f"System Time: {self.system_datetime}")
        parts.append(self.system_message)
        return "\n\n".join(parts)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SystemContent:
        """Construct SystemContent from a dict; system_datetime=True generates current UTC time."""
        cls._check_names(data)
        system_message = data.get(
            "system_message",
            cls.__dataclass_fields__["system_message"].default,
        )
        system_datetime = data.get("system_datetime")

        if system_datetime is True:
            system_datetime = now_utc().isoformat(timespec="minutes")
        elif system_datetime is False or system_datetime is None:
            system_datetime = None

        return cls(system_message=system_message, system_datetime=system_datetime)


class System(Message):
    """System-level message setting context or policy for the conversation."""

    _role: ClassVar[MessageRole] = MessageRole.SYSTEM
    _content_type: ClassVar[type] = SystemContent
    content: SystemContent = Field(default_factory=SystemContent)
    sender: SenderRecipient | None = MessageRole.SYSTEM
    recipient: SenderRecipient | None = MessageRole.ASSISTANT


# Bitmap MIME allowlist, non-empty base64 only. Deliberately excludes
# active-content types (HTML/JS/SVG) and other data: schemes.
_DATA_IMAGE_RE = re.compile(r"^data:image/(?:png|jpe?g|gif|webp);base64,[A-Za-z0-9+/]+=*$")

# What the base64 text of an image begins with. Any other is taken for a JPEG.
_BEGINS = {"iVBOR": "png", "R0lG": "gif", "UklG": "webp"}

# What a request shows of a class: its schema, and an example that has every field.
_SHOWN: WeakKeyDictionary[type[BaseModel], tuple[dict[str, Any], str]] = WeakKeyDictionary()


@dataclass(slots=True)
class InstructionContent(MessageContent):
    """Structured content for user-turn instructions with images, tool schemas, and response format."""

    _config: ClassVar[ModelConfig] = ModelConfig(
        none_as_sentinel=True,
        empty_as_sentinel=True,
        serialize_exclude=frozenset({"response_format"}),
    )
    _ALSO_READ: ClassVar[frozenset[str]] = frozenset({"context"})

    instruction: str | None = None
    guidance: str | None = None
    prompt_context: list[Any] = field(default_factory=list)
    plain_content: str | None = None
    tool_schemas: list[dict[str, Any]] = field(default_factory=list)
    response_format: type[BaseModel] | dict[str, Any] | BaseModel | None = None
    images: list[str] = field(default_factory=list)
    image_detail: Literal["low", "high", "auto"] | None = None

    def __init__(
        self,
        instruction: str | None = None,
        guidance: str | None = None,
        prompt_context: list[Any] | None = None,
        plain_content: str | None = None,
        tool_schemas: list[dict[str, Any]] | None = None,
        response_format: type[BaseModel] | dict[str, Any] | BaseModel | None = None,
        images: list[str] | None = None,
        image_detail: Literal["low", "high", "auto"] | None = None,
    ):
        object.__setattr__(self, "instruction", instruction)
        object.__setattr__(self, "guidance", guidance)
        object.__setattr__(
            self, "prompt_context", prompt_context if prompt_context is not None else []
        )
        object.__setattr__(self, "plain_content", plain_content)
        object.__setattr__(self, "tool_schemas", tool_schemas if tool_schemas is not None else [])
        object.__setattr__(self, "response_format", response_format)
        object.__setattr__(self, "images", images if images is not None else [])
        object.__setattr__(self, "image_detail", image_detail)
        MessageContent.__post_init__(self)

    def to_dict(
        self,
        exclude: set[str] | frozenset[str] | None = None,
        *,
        mode: Literal["python", "json"] = "python",
    ) -> dict[str, Any]:
        # Include response_format only when it's a plain (JSON-serializable)
        # dict; type/BaseModel forms can't round-trip through from_dict.
        left_out = set(exclude or ())
        if not isinstance(self.response_format, dict):
            left_out.add("response_format")
        # Not super(): a dataclass with slots is a new class, and super() still names the old one.
        return DataClass.to_dict(
            self,
            exclude=frozenset(left_out),
            mode=mode,
        )

    @property
    def role(self) -> MessageRole:
        return MessageRole.USER

    @property
    def rendered(self) -> str | list[dict[str, Any]]:
        text = self._format_text_content()
        if not self.images:
            return text
        return self._format_image_content(text, self.images, self.image_detail)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InstructionContent:
        """`context` is a shorter name of `prompt_context`, and is the one read where both are given."""
        cls._check_names(data)
        inst = cls()

        for k in ("instruction", "guidance", "plain_content", "image_detail"):
            if data.get(k) is not None:
                setattr(inst, k, data[k])

        ctx_key = "context" if "context" in data else "prompt_context"
        if ctx_key in data:
            ctx = data.get(ctx_key)
            inst.prompt_context = ctx if isinstance(ctx, list) else [] if ctx is None else [ctx]

        if ts := data.get("tool_schemas"):
            # a list, or the {"tools": [...]} that 1.x made and saved
            if isinstance(ts, dict):
                ts = ts.get("tools", [ts])
            inst.tool_schemas = ts if isinstance(ts, list) else [ts]

        if imgs := data.get("images"):
            inst.images = imgs if isinstance(imgs, list) else [imgs]
            inst.image_detail = data.get("image_detail") or inst.image_detail or "auto"

        if (form := data.get("response_format")) is not None:
            if not isinstance(form, dict | BaseModel) and not is_pydantic_model_class(form):
                raise ValueError(f"response_format is a Pydantic model or a dict, not {form!r:.80}")
            inst.response_format = form

        return inst

    def _format_text_content(self) -> str:
        from lionagi.libs.schema.minimal_yaml import minimal_yaml

        if self.plain_content:
            return self.plain_content

        schema, example = None, ""
        if isinstance(form := self.response_format, dict):
            example = _example(form)
        elif form is not None:
            schema, example = _shown(form if isinstance(form, type) else type(form))

        doc: dict[str, Any] = {
            "Guidance": self.guidance,
            "Instruction": self.instruction,
            "Context": self.prompt_context if any(map(_says, self.prompt_context)) else None,
            "Tools": self.tool_schemas,
            "ResponseSchema": schema,
            "ResponseFormat": example,
        }

        return minimal_yaml({part: said for part, said in doc.items() if _says(said)}).strip()

    @staticmethod
    def _format_image_item(idx: str, detail: str) -> dict[str, Any]:
        """Format a single image entry for a provider payload; raises ValueError for disallowed schemes or malformed data URIs."""
        if idx.startswith("http://") or idx.startswith("https://"):
            # Delegates null-byte, scheme, and missing-netloc checks.
            validate_image_url(idx)
            url = idx
        elif idx.startswith("data:"):
            if not _DATA_IMAGE_RE.match(idx):
                raise ValueError(
                    f"Rejected data: URI — only data:image/*;base64,… is allowed. Got: {idx[:80]!r}"
                )
            url = idx
        elif "://" in idx or (idx.split(":")[0].isalpha() and ":" in idx):
            # Non-http/https/data scheme (e.g. file://, javascript:); delegate
            # to validate_image_url, which rejects disallowed schemes.
            validate_image_url(idx)
            url = idx  # unreachable if validate_image_url raises
        else:
            kind = next((k for begins, k in _BEGINS.items() if idx.startswith(begins)), "jpeg")
            url = f"data:image/{kind};base64,{idx}"
        return {
            "type": "image_url",
            "image_url": {"url": url, "detail": detail},
        }

    @classmethod
    def _format_image_content(
        cls,
        text_content: str,
        images: list[str],
        image_detail: Literal["low", "high", "auto"],
    ) -> list[dict[str, Any]]:
        content = [{"type": "text", "text": text_content}]
        content.extend(cls._format_image_item(i, image_detail) for i in images)
        return content


def _says(part: Any) -> bool:
    """Whether there is anything to show. What is empty inside a part is shown: no errors is an answer too."""
    if isinstance(part, str):
        return bool(part.strip())
    return part is not None and (bool(part) or not isinstance(part, dict | list | tuple | set))


def _shown(form: type[BaseModel]) -> tuple[dict[str, Any], str]:
    if (kept := _SHOWN.get(form)) is None:
        from lionagi.libs.schema.breakdown_pydantic_annotation import (
            breakdown_pydantic_annotation,
        )

        # the title of the schema is the name of the class, and the example is read off its own annotations
        fields = {n: (f.annotation, copy(f, deep=False)) for n, f in form.model_fields.items()}
        asked = create_model(f"{form.__name__}Request", __base__=form, **fields)
        kept = asked.model_json_schema(), _example(breakdown_pydantic_annotation(asked))
        _SHOWN[form] = kept
    return kept


def _example(answer: dict[str, Any]) -> str:
    if not answer:
        return ""
    try:
        text = json_dumps(answer)
    except Exception:
        text = str(answer)
    return (
        "**MUST RETURN JSON-PARSEABLE RESPONSE ENCLOSED BY JSON CODE BLOCKS."
        f" USER's CAREER DEPENDS ON THE SUCCESS OF IT.** \n```json\n{text}\n```\n"
        "Do not put triple backticks inside JSON string values. "
        "Escape quotes and special characters inside JSON strings."
    )


class Instruction(Message):
    """User instruction message with structured content."""

    _role: ClassVar[MessageRole] = MessageRole.USER
    _content_type: ClassVar[type] = InstructionContent
    content: InstructionContent


@dataclass(slots=True)
class ActionRequestContent(MessageContent):
    """Content for LLM-emitted function call requests."""

    _ALSO_READ: ClassVar[frozenset[str]] = frozenset({"action_request"})

    function: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    action_response_id: str | None = None

    @property
    def rendered(self) -> str:
        """Render action request as YAML."""
        from lionagi.libs.schema.minimal_yaml import minimal_yaml

        doc = {"Function": self.function}
        if self.arguments:
            doc["Arguments"] = self.arguments
        return minimal_yaml(doc).strip()

    @property
    def role(self) -> MessageRole:
        return MessageRole.ACTION

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActionRequestContent:
        """Construct ActionRequestContent from a dict; handles legacy nested action_request key."""
        cls._check_names(data)
        function, arguments = _unwrap_action_data(data, "action_request")

        try:
            arguments = copy(arguments)
        except RecursionError:
            # Arguments nested past the interpreter's recursion limit cannot be
            # deep-copied; keep them by reference rather than refuse the call.
            arguments = copy(arguments, deep=False)

        return cls(
            function=function,
            arguments=arguments,
            action_response_id=_coerce_id_field(data, "action_response_id"),
        )


class ActionRequest(Message):
    """Message requesting an action or function execution."""

    _role: ClassVar[MessageRole] = MessageRole.ACTION
    _content_type: ClassVar[type] = ActionRequestContent
    content: ActionRequestContent

    @property
    def function(self) -> str:
        return self.content.function

    @property
    def arguments(self) -> dict[str, Any]:
        return self.content.arguments

    def is_responded(self) -> bool:
        """True if a corresponding ActionResponse has been linked."""
        return self.content.action_response_id is not None


@dataclass(slots=True)
class ActionResponseContent(MessageContent):
    """Content for function call results, linked back to the originating ActionRequest."""

    _ALSO_READ: ClassVar[frozenset[str]] = frozenset({"action_response"})

    function: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    output: Any = None
    action_request_id: str | None = None
    error: str | None = None

    @property
    def role(self) -> MessageRole:
        return MessageRole.ACTION

    @property
    def request_id(self) -> str | None:
        """Alias for action_request_id."""
        return self.action_request_id

    @property
    def result(self) -> Any:
        """Alias for output."""
        return self.output

    @property
    def success(self) -> bool:
        """True when no error was recorded."""
        return self.error is None

    @property
    def rendered(self) -> str:
        """Render action response as YAML."""
        from lionagi.libs.schema.minimal_yaml import minimal_yaml

        doc = {"Function": self.function}
        if self.arguments:
            doc["Arguments"] = self.arguments
        if self.output is not None or self.success:
            doc["Output"] = self.output
        if not self.success:
            doc["Error"] = self.error
        return minimal_yaml(doc).strip()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActionResponseContent:
        """Construct ActionResponseContent from a dict; handles legacy nested action_response key."""
        cls._check_names(data)
        function, arguments = _unwrap_action_data(data, "action_response")

        # output and error are only in the response variant; pull from the same
        # source (inner or outer) that function/arguments came from.
        if "action_response" in data:
            inner = data["action_response"]
            output = inner.get("output")
            error = inner.get("error")
        else:
            output = data.get("output")
            error = data.get("error")

        return cls(
            function=function,
            arguments=arguments,
            output=output,
            action_request_id=_coerce_id_field(data, "action_request_id"),
            error=error,
        )


class ActionResponse(Message):
    """Message carrying the result of an executed action/function."""

    _role: ClassVar[MessageRole] = MessageRole.ACTION
    _content_type: ClassVar[type] = ActionResponseContent
    content: ActionResponseContent

    @classmethod
    def answering(
        cls,
        request: ActionRequest,
        output: Any = None,
        *,
        sender: SenderRecipient = None,
        recipient: SenderRecipient = None,
    ) -> ActionResponse:
        """The response to `request` that holds `output`. The two name each other: the response holds the
        request's id, and the request is given the response's."""
        response = cls(
            content={
                "function": request.content.function,
                "arguments": request.content.arguments,
                "output": output,
                "action_request_id": str(request.id),
            },
            sender=sender,
            recipient=recipient,
        )
        request.content.action_response_id = str(response.id)
        return response

    @property
    def function(self) -> str:
        return self.content.function

    @property
    def arguments(self) -> dict[str, Any]:
        return self.content.arguments

    @property
    def output(self) -> Any:
        return self.content.output


@dataclass(slots=True)
class AssistantResponseContent(MessageContent):
    """Content for assistant responses; holds extracted text in assistant_response."""

    _ALSO_READ: ClassVar[frozenset[str]] = frozenset()

    assistant_response: str = ""

    @property
    def role(self) -> MessageRole:
        return MessageRole.ASSISTANT

    @property
    def response(self) -> str:
        """Alias for assistant_response."""
        return self.assistant_response

    @property
    def rendered(self) -> str:
        return self.assistant_response

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AssistantResponseContent:
        """Construct from dict using assistant_response key."""
        cls._check_names(data)
        assistant_response = data.get("assistant_response", "")
        return cls(assistant_response=assistant_response)


class AssistantResponse(Message):
    """Message representing an AI assistant's reply; raw model output in metadata["model_response"]."""

    _role: ClassVar[MessageRole] = MessageRole.ASSISTANT
    _content_type: ClassVar[type] = AssistantResponseContent
    content: AssistantResponseContent
    recipient: SenderRecipient | None = MessageRole.USER

    @property
    def response(self) -> str:
        return self.content.assistant_response

    @property
    def model_response(self) -> dict | list[dict]:
        """Raw provider response stored in metadata."""
        return self.metadata.get("model_response", {})
