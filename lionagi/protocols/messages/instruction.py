from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal
from weakref import WeakKeyDictionary

from pydantic import BaseModel, create_model

from lionagi.ln import copy, is_pydantic_model_class, json_dumps
from lionagi.ln.types import ModelConfig

from .message import Message, MessageContent, MessageRole
from .validators import validate_image_url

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
        from lionagi.ln.types import DataClass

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
