# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import JsonValue

from lionagi._errors import EmptyOutgoingContentError
from lionagi.ln._to_list import to_list
from lionagi.ln.types import is_sentinel
from lionagi.protocols.messages import (
    ActionResponse,
    AssistantResponse,
    Instruction,
    MessageRole,
    System,
)
from lionagi.protocols.messages._result_projection import _projection_session
from lionagi.protocols.messages._result_render import _ResultItem, _ToolResultTail
from lionagi.protocols.messages.assistant_response import AssistantResponseContent
from lionagi.protocols.messages.instruction import InstructionContent
from lionagi.protocols.messages.message import Message, MessageContent

from ..types import ChatParam, RunParam

if TYPE_CHECKING:
    from lionagi.protocols.context_providers import ProviderReport
    from lionagi.session.branch import Branch

# ReAct's caller context while one of its later calls runs (ReAct.py). That call's request shows
# the context once: `_prepare_run_kwargs`, in the same pass that renders the history, leaves it out
# of every rendered instruction after the first one carrying it, the current turn included.
_react_context: ContextVar[list[Any] | None] = ContextVar("_react_context", default=None)


@dataclass
class _PreparedContent:
    """A prepared content item and, when safe, its reusable source rendering."""

    source: Message | None = None
    cache_variant: str | None = None
    content: MessageContent | None = None
    tool_refs: list[Any] | None = None
    # Context providers' blocks kept for this turn, sent after its content as one more block.
    context: tuple[str, ...] = ()
    # With the prompt cache placed: the round's tool results, rendered as their own text block
    # ahead of the content (``results_of`` names the results it renders).
    results: str | None = None
    results_of: tuple[Any, ...] = ()

    @property
    def base_content(self) -> MessageContent:
        if self.content is not None:
            return self.content
        if self.source is not None:
            return self.source.content
        raise RuntimeError("Prepared content has neither source nor content.")

    @property
    def role(self) -> MessageRole:
        return self.base_content.role

    @property
    def role_text(self) -> str:
        role = self.role
        return role.value if isinstance(role, MessageRole) else str(role)

    def _history_content(self, content, **updates):
        if self.cache_variant == "prepared_instruction":
            return content.with_updates(tool_schemas=[], response_format=None, **updates)
        if self.cache_variant == "instruction_tool_refs":
            return content.with_updates(tool_schemas=self.tool_refs or [], **updates)
        return content

    def materialize(self, **updates) -> MessageContent:
        """Detach a history overlay before changing its instruction or assistant response."""
        if self.content is None:
            if self.source is None:
                raise RuntimeError("Prepared content has neither source nor content.")
            if self.cache_variant == "prepared_assistant":
                self.content = self.source.content.with_updates(**updates)
            else:
                self.content = self._history_content(self.source.content, **updates)
            self.source = None
            self.cache_variant = None
            self.tool_refs = None
        elif updates:
            self.content = self.content.with_updates(**updates)
        return self.content

    def render(self, use_cache: bool):
        if use_cache and self.source is not None and self.cache_variant is not None:
            source = self.source
            variant = self.cache_variant
            if variant == "instruction_tool_refs":
                named = "\x00".join(r for r in self.tool_refs or [] if isinstance(r, str))
                variant = f"{variant}\x00{named}"
            rendered = source._render_cached(
                variant, lambda: self._history_content(source.content).rendered
            )
        else:
            rendered = self.materialize().rendered
        # Whitespace-only text carries no content, and some providers refuse
        # the entire request when it contains an empty text block.
        return "" if isinstance(rendered, str) and not rendered.strip() else rendered


def _tool_name(schema: Any) -> str | None:
    """The function name a tool schema carries, or None."""
    if not isinstance(schema, dict):
        return None
    function = schema.get("function")
    name = function.get("name") if isinstance(function, dict) else schema.get("name")
    return name if isinstance(name, str) and name else None


def _tool_refs(schemas: Sequence[Any], registered: frozenset[str]) -> list[Any]:
    """ADR-0127 D2: the requested tools as an instruction shows them when the system block
    carries the tool section. A tool the Branch has registered is named, since its definition
    is in that section; any other schema stays whole, so no definition is lost."""
    return [name if (name := _tool_name(s)) in registered else s for s in schemas]


def _build_instruction(
    branch: "Branch",
    instruction: JsonValue | Instruction,
    param: ChatParam,
) -> Instruction:
    to_exclude = {
        "imodel",
        "imodel_kw",
        "include_token_usage_to_model",
        "progression",
        "turn_origin",
    }
    if isinstance(param, RunParam):
        to_exclude.add("stream_persist")
        to_exclude.add("persist_dir")
        to_exclude.add("snapshot_dir")

    params = param.to_dict(exclude=to_exclude)
    if isinstance(instruction, Instruction):
        # an empty default is nothing the caller gave, and would erase what the instruction holds
        params = {k: v for k, v in params.items() if v}
        if "images" not in params and params.get("image_detail") == "auto":
            del params["image_detail"]
    params["sender"] = param.sender or branch.user or "user"
    params["recipient"] = param.recipient or branch.id
    params["instruction"] = instruction

    return branch.msgs.create_instruction(**params)


def _render_context(context: Sequence[Any]) -> list[str]:
    """Each context item as an instruction renders it, an entry of its context list."""
    from lionagi.libs.schema.minimal_yaml import minimal_yaml

    return [minimal_yaml([value]) for value in context]


def _held_context(instruction: Instruction) -> list[str]:
    """The instruction's context items as it renders them, through its render cache.

    The cache renders afresh whenever the content changed in place or holds a value whose
    change it cannot observe, the rule the history's own rendering follows, so a stored
    context changed in place is read as it renders now.
    """
    held = instruction.content.prompt_context
    return instruction._render_cached("context_items", lambda: _render_context(held))


def _carries_context(instruction: Instruction, shown: Sequence[str]) -> bool:
    """Whether the instruction, rendered now, shows every one of these rendered context items.

    An instruction renders the context it was sent with as a list, one entry per item,
    unless plain content replaces its rendering. Each item has to render as the same text
    as a different item the instruction holds, so ``True`` does not stand in for ``1``
    nor ``0.0`` for ``-0.0``, and a context that repeats an item is carried only by an
    instruction that holds it as often. A value that cannot be rendered answers no.
    """
    if instruction.content.plain_content:
        return False
    try:
        if len(instruction.content.prompt_context) < len(shown):
            return False
        held = _held_context(instruction)
        for text in shown:
            if text not in held:
                return False
            held.remove(text)
    except Exception:
        return False
    return True


def _history_carriers(branch: "Branch", progression: Sequence, shown: Sequence[str]) -> list[int]:
    """The positions in ``progression`` of the instructions the history pass of
    ``_prepare_run_kwargs`` renders carrying the context, oldest first.

    Mirrors that pass: action responses fold into the next instruction, other message
    kinds are skipped, and an instruction that directly follows another instruction is
    dropped, so of consecutive instructions only the first is rendered.
    """
    carriers = []
    previous = None
    for i, msg in enumerate(branch.msgs.messages[j] for j in progression):
        if isinstance(msg, ActionResponse) or not isinstance(msg, AssistantResponse | Instruction):
            continue
        if (
            isinstance(msg, Instruction)
            and (previous is None or isinstance(previous, AssistantResponse))
            and _carries_context(msg, shown)
        ):
            carriers.append(i)
        previous = msg
    return carriers


def _without_context(instruction: Instruction, shown: Sequence[str]) -> list[Any]:
    """The instruction's context with the items rendered as ``shown`` left out, one held
    item per shown item; only for an instruction that carries them."""
    held = list(instruction.content.prompt_context)
    rendered = _held_context(instruction)
    for text in shown:
        k = rendered.index(text)
        del rendered[k], held[k]
    return held


def _prepare_run_kwargs(
    branch: "Branch",
    instruction: JsonValue | Instruction,
    param: ChatParam,
    *,
    ins: Instruction | None = None,
    context_blocks: Sequence[str] | None = None,
    imodel: Any = None,
    _use_render_cache: bool = True,
    include_cache_view: bool = True,
) -> tuple[Instruction, dict, dict | None]:
    """Return the instruction, provider request kwargs and optional placement view.

    A placed compile owns its view. It may record first-round message ids under ``round``
    and (message index, block index) coordinates for ``round_end`` and the newest ``note``.
    Merged requests and sizing compiles that omit the anchor walk return ``None``.
    """
    if ins is None:
        ins = _build_instruction(branch, instruction, param)
    places_cache = getattr(getattr(imodel, "endpoint", None), "places_prompt_cache", False)
    projection = _projection_session(branch, imodel)
    if places_cache:
        return _render_placed(
            branch, ins, param, projection, context_blocks, _use_render_cache, include_cache_view
        )
    return _render_merged(branch, ins, param, projection, context_blocks, _use_render_cache)


def _progression(branch, param):
    """The messages shown before the instruction: those the call names, which may be none, or the Branch's."""
    if param.progression is None or is_sentinel(param.progression):
        return branch.progression
    return param.progression


def _turn_history(branch, progression, ins):
    """Return history and the current instruction content with request-local ReAct context removal."""
    # Put the caller's ReAct context at its first rendered occurrence. Omit it
    # from later rendered instructions and the current turn using request-local copies,
    # so other requests can still render the stored instructions.
    current = ins.content
    leave_out = set()
    shown = None
    if context := _react_context.get():
        try:
            shown = _render_context(context)
        except Exception:
            shown = None  # An unrenderable item is safer kept twice than silently lost.
    if shown is not None:
        carriers = _history_carriers(branch, progression, shown)
        if carriers:
            leave_out = set(carriers[1:])
            if _carries_context(ins, shown):
                current = current.with_updates(prompt_context=_without_context(ins, shown))

    # Context selection and messages() iteration are part of one synchronous
    # compile. Nothing can await between the decision and the history read.
    def messages():
        for i, uid in enumerate(progression):
            msg = branch.msgs.messages[uid]
            yield msg, _without_context(msg, shown) if i in leave_out else None

    return messages(), current


def _retain_history(entries):
    """Keep the first instruction of adjacent instructions, skipping unset entries."""
    prior_assistant = True
    for entry in entries:
        if entry.role == MessageRole.UNSET:
            continue
        assistant = isinstance(entry.base_content, AssistantResponseContent)
        if assistant or prior_assistant:
            yield entry
        prior_assistant = assistant


def _merge_assistants(entries):
    merged = []
    for entry in entries:
        if (
            merged
            and isinstance(entry.base_content, AssistantResponseContent)
            and isinstance(merged[-1].base_content, AssistantResponseContent)
        ):
            left = merged[-1].materialize()
            left.assistant_response = (
                f"{left.assistant_response}\n\n{entry.base_content.assistant_response}"
            )
        else:
            merged.append(entry)
    return merged


def _guidance(content):
    value = content.guidance or ""
    if isinstance(value, str):
        return value
    from lionagi.libs.schema.minimal_yaml import minimal_yaml

    return minimal_yaml(value).strip()


def _system_head(entries, current, guidance):
    """Apply the system's first-instruction rules, including the empty-history case.

    With no history the current instruction opens the request. ``current`` already holds the
    results of tools that ran before it, so it is the copy that takes the system text.
    """
    head = entries[0].materialize() if entries else current
    if not isinstance(head, InstructionContent):
        raise ValueError("First message in progression must be an Instruction or System")
    updated = head.with_updates(guidance=guidance(head))
    if not entries:
        return updated
    first = entries[0]
    first.content = updated
    return current


def _render_entries(entries, ins, use_cache):
    current_rendered = None
    for i, entry in enumerate(entries):
        source = entry.source  # materialization can release the source
        rendered = entry.render(use_cache)
        if i == len(entries) - 1:
            current_rendered = rendered
        if rendered or entry.results is not None:
            yield i, entry, source, rendered

    # If the caller supplied real content but it rendered empty and got
    # filtered out above, the call would silently go out carrying only
    # scaffolding — worse than a loud failure.
    if entries and _has_real_instruction_text(ins.content) and not current_rendered:
        _instruction_text = getattr(ins.content, "instruction", None)
        _plain_content = getattr(ins.content, "plain_content", None)
        _instruction_len = len(_instruction_text) if _instruction_text else 0
        _plain_content_len = len(_plain_content) if _plain_content else 0
        _has_images = bool(getattr(ins.content, "images", None))
        raise EmptyOutgoingContentError(
            "Refusing to call the model: the assembled outgoing message list "
            "is empty for the current turn despite a non-empty instruction "
            f"being supplied (instruction_len={_instruction_len}, "
            f"plain_content_len={_plain_content_len}, has_images={_has_images}). "
            "The instruction content was lost or filtered during message "
            "assembly — this is a bug, not a valid empty-prompt call."
        )


def _render_merged(branch, ins, param, projection, context_blocks, use_cache):
    """Compile results into instruction context and fold system text into the first turn."""
    history, current = _turn_history(branch, _progression(branch, param), ins)
    pending = []
    entries = []

    def merged_context(content, context):
        extended = list(context)
        added = []
        for item in _result_items(pending, projection):
            if item.value not in extended:
                extended.append(item.value)
                added.append(item)
        if (
            added
            and use_cache
            and type(content) is InstructionContent
            and not content.plain_content
        ):
            return [*context, _ToolResultTail(added)]
        return extended

    for msg, context in history:
        if isinstance(msg, ActionResponse):
            pending.append(msg)
        elif isinstance(msg, AssistantResponse):
            entries.append(_PreparedContent(source=msg, cache_variant="prepared_assistant"))
        elif isinstance(msg, Instruction):
            if pending:
                context = merged_context(
                    msg.content, msg.content.prompt_context if context is None else context
                )
                pending = []
            entry = _PreparedContent(source=msg, cache_variant="prepared_instruction")
            if context is not None:
                entry.materialize(prompt_context=context)
            entries.append(entry)
    if pending:
        current = current.with_updates(
            prompt_context=merged_context(current, current.prompt_context)
        )
    entries = _merge_assistants(_retain_history(entries))
    if branch.msgs.system:

        def guidance(content):
            g = _guidance(content)
            injected = "\n".join(context_blocks) if context_blocks else ""
            system = branch.msgs.system.rendered
            if not injected:
                return system + g
            return "\n\n".join(part for part in (system, injected, g) if part)

        current = _system_head(entries, current, guidance)
    entries.append(_PreparedContent(content=current))

    kw = (param.imodel_kw or {}).copy()
    messages = []
    pending_blocks = "\n".join(context_blocks or ())
    needs_block_fold = bool(pending_blocks)
    for i, entry, _, rendered in _render_entries(entries, ins, use_cache):
        if i == 0 and branch.msgs.system and not entry.base_content.plain_content:
            needs_block_fold = False
        if needs_block_fold and isinstance(entry.base_content, InstructionContent):
            content = entry.materialize()
            if content.plain_content:
                content = content.with_updates(
                    plain_content=f"{pending_blocks}\n{content.plain_content}"
                )
            else:
                content = content.with_updates(
                    guidance="\n".join(
                        part for part in (pending_blocks, _guidance(content)) if part
                    )
                )
            rendered = content.rendered
            needs_block_fold = False
        messages.append({"role": entry.role_text, "content": rendered})
    if needs_block_fold and pending_blocks.strip():
        messages.append({"role": "user", "content": pending_blocks})
    kw["messages"] = messages
    return ins, kw, None


def _render_placed(branch, ins, param, projection, context_blocks, use_cache, include_cache_view):
    """Keep system, tool-result and per-turn context blocks stable for prompt-cache placement."""
    from lionagi.libs.schema.minimal_yaml import minimal_yaml

    # ADR-0127 Amendment 2 keeps each turn's gathered blocks on its instruction
    # and resends them with that instruction in later history. A repeated gather
    # for the same instruction keeps the first copy.
    if context_blocks and _TURN_CONTEXT not in ins.metadata:
        ins.metadata[_TURN_CONTEXT] = list(context_blocks)
    # ADR-0127 D2 renders the registered tool set once in the system blocks.
    # Current and historical instructions use tool references and retain their
    # response format so the same instruction renders the same bytes.
    schemas = [] if _no_tool_section.get() else branch.acts.schema_list
    registered = frozenset(name for schema in schemas if (name := _tool_name(schema)))
    tool_section = minimal_yaml({"Tools": schemas}).strip() if schemas else None
    progression = _progression(branch, param)
    history, current = _turn_history(branch, progression, ins)
    frozen = _frozen_projection(branch)
    pending = []
    entries = []

    def results():
        return _ToolResultTail(_result_items(pending, projection, frozen)).block(use_cache)

    for msg, context in history:
        if isinstance(msg, ActionResponse):
            pending.append(msg)
        elif isinstance(msg, AssistantResponse):
            if pending:
                # ADR-0130 Amendment 4 gives results whose next instruction
                # is gone their own user message at the original position,
                # with the bytes they carried at the head of that message.
                entries.append(
                    _PreparedContent(
                        content=InstructionContent(plain_content=results()),
                        results_of=tuple(pending),
                    )
                )
                pending = []
            entries.append(_PreparedContent(source=msg, cache_variant="prepared_assistant"))
        elif isinstance(msg, Instruction):
            entry = _PreparedContent(
                source=msg,
                cache_variant="instruction_tool_refs",
                tool_refs=_tool_refs(msg.content.tool_schemas, registered),
                context=_turn_context(msg),
                results=results() if pending else None,
                results_of=tuple(pending),
            )
            if context is not None:
                entry.materialize(prompt_context=context)
            entries.append(entry)
            pending = []

    current_results = results() if pending else None
    entries = list(_retain_history(entries))
    if branch.msgs.system:
        current = _system_head(entries, current, _guidance)
    entries.append(
        _PreparedContent(
            content=current.with_updates(tool_schemas=_tool_refs(current.tool_schemas, registered)),
            context=_turn_context(ins),
            results=current_results,
            results_of=tuple(pending),
        )
    )
    kw = (param.imodel_kw or {}).copy()
    # ADR-0127 D3 places system text in its own block. The merged renderer
    # folds system text into the first instruction.
    stable = []
    if branch.msgs.system and branch.msgs.system.rendered:
        stable.append(branch.msgs.system.rendered)
    if tool_section:
        stable.append(tool_section)
    if stable:
        kw["system_blocks"] = stable

    view = {} if include_cache_view else None
    round_ids = _round_ids(branch, progression) if view is not None else None
    if round_ids:
        view["round"] = round_ids
    messages = []
    for _, entry, source, rendered in _render_entries(entries, ins, use_cache):
        if rendered and entry.context:
            rendered = _with_context(rendered, entry.context)
        if entry.results is not None:
            rendered = [
                {"type": "text", "text": entry.results},
                *(_as_blocks(rendered) if rendered else []),
            ]
        elif entry.results_of:
            rendered = _as_blocks(rendered)
        role = entry.role_text
        if role == "assistant" and messages and messages[-1]["role"] == "assistant":
            # Each joined response or later note adds a block, preserving
            # the earlier assistant blocks' bytes.
            previous = _as_blocks(messages[-1]["content"])
            slot = len(previous)
            messages[-1]["content"] = [*previous, *_as_blocks(rendered)]
        else:
            slot = 0
            messages.append({"role": role, "content": rendered})
        if view is not None:
            last = slot + len(_as_blocks(rendered)) - 1
            _note_view(view, source, entry, len(messages) - 1, slot, last, round_ids)
    kw["messages"] = messages
    return ins, kw, view


async def _apply_context_providers(
    branch: "Branch",
    instruction: JsonValue | Instruction,
    param: ChatParam,
    *,
    ins: Instruction | None = None,
) -> tuple[Instruction | None, "ProviderReport | None"]:
    """Gather registered ContextProviders for call-local prompt rendering.

    Returns ``(None, None)`` when no providers are registered (zero-overhead
    path), or when the branch has no system message (no render target —
    providers are skipped, not invoked; see ``branch.last_context_report``).
    ``ins``, when given, is reused as-is rather than building a second
    Instruction, since the caller's copy may already reflect a side-effecting
    gather.
    """
    if not branch._context_providers:
        return None, None

    from lionagi.protocols.context_providers import ProviderReport

    if not branch.msgs.system:
        report = ProviderReport(skipped=list(branch._context_providers.names))
        branch._last_context_report.set(report)
        branch._last_context_report_fallback = report
        return None, report

    if ins is None:
        ins = _build_instruction(branch, instruction, param)
    report = await branch._context_providers.gather(branch, ins)
    branch._last_context_report.set(report)
    branch._last_context_report_fallback = report
    return ins, report


def _has_real_instruction_text(content) -> bool:
    """True if an InstructionContent carries caller-supplied text/media.

    Deliberately ignores ``guidance``/``prompt_context`` (scaffolding this
    module injects itself) so the check reflects only what the caller asked
    for, not what the system/context providers added around it.
    """
    if content is None:
        return False
    return bool(
        getattr(content, "instruction", None)
        or getattr(content, "plain_content", None)
        or getattr(content, "images", None)
    )


def _result_items(responses, projection, frozen=(frozenset(), None)) -> list[_ResultItem]:
    members, protected = frozen
    items = []
    for response in to_list(responses, flatten=True, unique=True):
        used = protected if members and str(response.id) in members else projection
        items.append(_ResultItem.collect(response, used))
    return items


# Set while an LNDL round runs whose tools are shown only as LNDL calls (lndl_middle.py): that
# round's request carries no tool section in a cached system block.
_no_tool_section: ContextVar[bool] = ContextVar("_no_tool_section", default=False)

# Instruction metadata key holding the context blocks gathered for that instruction's turn.
_TURN_CONTEXT = "context_blocks"


def _turn_context(message: Any) -> tuple[str, ...]:
    """The context blocks kept on an instruction for its turn, or none."""
    if not isinstance(message, Instruction):
        return ()
    blocks = message.metadata.get(_TURN_CONTEXT)
    if isinstance(blocks, list) and all(isinstance(block, str) for block in blocks):
        return tuple(blocks)
    return ()


def _with_context(rendered: str | list, blocks: tuple[str, ...]) -> list:
    """A turn's rendered content followed by its context blocks as one more text block."""
    parts = [{"type": "text", "text": rendered}] if isinstance(rendered, str) else list(rendered)
    return [*parts, {"type": "text", "text": "\n".join(blocks)}]


def _as_blocks(rendered: str | list) -> list:
    return [{"type": "text", "text": rendered}] if isinstance(rendered, str) else list(rendered)


def _frozen_projection(branch: "Branch") -> tuple[frozenset, Any]:
    """The protected round's member ids and the projection its results compile with."""
    from lionagi.service._prompt_cache import protection

    record = protection(branch.metadata)
    if not record or not record.get("included"):
        return frozenset(), None
    from lionagi.protocols.messages._result_projection import _authority, _ProjectionSession

    bound = (record.get("projection") or {}).get("max_chars")
    current = _authority.get()
    authority = current[1] if current is not None and current[0] is branch else None
    session = (
        _ProjectionSession(branch, bound, authority=authority) if isinstance(bound, int) else None
    )
    return frozenset(record.get("members") or ()), session


def _round_ids(branch: "Branch", progression: Sequence) -> tuple | None:
    """The first round's member ids: the protection record's once decided, else the view's."""
    from lionagi.service._prompt_cache import protection

    record = protection(branch.metadata)
    if record is not None:
        return tuple(record["members"]) or None
    return first_round(branch, progression)


def first_round(branch: "Branch", progression: Sequence) -> tuple[str, ...] | None:
    """The ids of the first round in the active view, in order: the first instruction, its
    answer and that answer's tool calls and results, up to the next instruction, answer or
    compaction note; None until that round has an answer."""
    ids: list[str] = []
    answered = False
    for uid in progression:
        msg = branch.msgs.messages[uid]
        if isinstance(msg, System):
            continue
        if is_note(msg):
            # A note stands for the rounds it folded, never for this one.
            break
        if isinstance(msg, Instruction):
            if ids:
                break
        elif not ids:
            return None
        if isinstance(msg, AssistantResponse):
            if answered:
                break
            answered = True
        ids.append(str(msg.id))
    return tuple(ids) if answered else None


def is_note(message: Any) -> bool:
    """A compaction note, recognized by the provenance the context tool writes on it."""
    return isinstance(message, AssistantResponse) and "context_first_index" in message.metadata


def _note_view(view: dict, source, entry, index: int, slot: int, last: int, round_ids) -> None:
    """Record where the newest note and the end of the first round sit in the messages."""
    if source is not None and is_note(source):
        view["note"] = (index, last)
    if not round_ids:
        return
    # The round's results open the message that follows its answer: its last block is theirs.
    if entry.results_of and all(str(r.id) in round_ids for r in entry.results_of):
        view["round_end"] = (index, slot)
    elif source is not None and str(source.id) in round_ids:
        view["round_end"] = (index, last)
