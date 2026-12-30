# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import logging
import math
import os
import sys
from collections.abc import AsyncGenerator, Mapping
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
from pydantic import JsonValue

from lionagi._errors import InputTokenCapError
from lionagi._provider_errors import (
    ProviderEmptyTurnError,
    ProviderError,
    WorkerLivenessError,
    classify_provider_error,
)
from lionagi._removed import warn_removed
from lionagi.ln import acreate_path, json_dumps
from lionagi.ln._json_dump import _to_json_value
from lionagi.ln.concurrency import current_time, fail_after, run_sync
from lionagi.models.note import Note
from lionagi.protocols.messages import (
    ActionRequest,
    AssistantResponse,
    AssistantResponseContent,
    Instruction,
)
from lionagi.service._admission_notice import _flow_attempt, _flow_observer, _on_subagent_admission
from lionagi.service.accounts._usage_shape import CACHE_WRITE_LIFETIMES, cache_write_split
from lionagi.service.connections import AgenticEndpoint
from lionagi.service.connections.agentic_endpoint import (
    _UNHELD_SESSION_TEXT,
    _in_conversation,
    _turn_continuation,
)
from lionagi.service.types.stream_chunk import StreamChunk

from .._api_hooks import emit_api_post_call, emit_api_pre_call, emit_api_stream_chunk
from .._turn_origin import consume_turn_origin
from ..chat._prepare import _apply_context_providers, _build_instruction, _prepare_run_kwargs
from ..types import ChatParam, ParseParam, RunParam

if TYPE_CHECKING:
    from lionagi.protocols.messages.message import RoledMessage
    from lionagi.session.branch import Branch

from lionagi.operations._observe import (
    StopStream as _StopStream,
)
from lionagi.operations._observe import (
    check_control as _check_control,
)
from lionagi.operations.run.stream_buffer import (
    STREAM_CHUNK_MARKER,
    _plain,
    legacy_fallback_text,
)

logger = logging.getLogger(__name__)


async def _write_branch_snapshot(branch: Branch, snapshot_dir: str | Path) -> None:
    """Atomically write ``branch``'s current state to ``snapshot_dir/{branch.id}.json``.

    Writes to a sibling temp file then ``os.replace``s it into place, so a
    process kill mid-write never leaves a torn, unparseable snapshot behind.
    """
    fp = await acreate_path(
        snapshot_dir,
        str(branch.id),
        ".json",
        file_exist_ok=True,
    )
    tmp_fp = anyio.Path(str(fp) + ".tmp")
    async with await anyio.open_file(tmp_fp, "w") as f:
        # A non-finite float would be written as `null`, which no reader can
        # tell apart from a genuine null once the snapshot is on disk.
        await f.write(json_dumps(branch.to_dict(), check_non_finite=True))
    await run_sync(partial(os.replace, str(tmp_fp), str(fp)))


async def _append_chunk(buffer_path, chunk) -> None:
    """Append a strict JSON projection, retaining text if serialization fails."""
    payload = None
    try:
        payload = chunk if isinstance(chunk, StreamChunk) else chunk.to_dict()
        projected = _to_json_value(payload)
        if isinstance(chunk, StreamChunk):
            projected[STREAM_CHUNK_MARKER] = True
        line = json_dumps(projected)
    except Exception as exc:
        nonfinite = (
            type(exc) is ValueError
            and exc.args
            and type(exc.args[0]) is str
            and exc.args[0].startswith("cannot serialize non-finite float at ")
        )
        failure = "non-finite float" if nonfinite else "unserializable value"
        if isinstance(chunk, StreamChunk):
            kind = _plain(chunk.type) or "error"
            content = _plain(chunk.content) or ""
            fallback = {
                STREAM_CHUNK_MARKER: True,
                "type": kind,
                "content": content,
                "serialization_error": failure,
            }
        else:
            data = payload if isinstance(payload, Mapping) else {}
            if payload is None:
                # A failing legacy adapter may still expose its text directly.
                # Read only these fields and never call its serializer again.
                for name in ("content", "text"):
                    try:
                        value = getattr(chunk, name, None)
                    except Exception:
                        value = None
                    if (value := _plain(value)) is not None:
                        data[name] = value
            text = legacy_fallback_text(data)
            text = text or ""
            fallback = {"text": text, "serialization_error": failure}
        line = json.dumps(fallback, ensure_ascii=True, separators=(",", ":"))
    # A failing close must not hide a non-I/O write failure or cancellation.
    body_error = None
    try:
        async with await anyio.open_file(buffer_path, "a") as f:
            try:
                await f.write(line + "\n")
            except BaseException as exc:
                body_error = exc
                raise
    except OSError:
        if body_error is not None and not isinstance(body_error, OSError):
            raise body_error from None
        raise


async def _stream_with_deadline(model, api_call, deadline: float | None, *, watch=None):
    """Iterate model.stream(api_call) with per-__anext__ anyio cancel scope; transparent passthrough when deadline is None.

    Explicitly closes the underlying stream on any exit instead of leaving it
    to async-generator GC — for a CLI provider, that cascades down to the
    subprocess reader and terminates the process group instead of leaking an
    orphaned subprocess. See docs/internals/providers.md#run-stream-cleanup-cascade.
    """
    agen = model.stream(api_call=api_call)
    try:
        with watch or _flow_attempt("stream") as observed:
            stream_iter = agen.__aiter__()
            while True:
                try:
                    if deadline is not None:
                        remaining = deadline - current_time()
                        if remaining <= 0:
                            if observed:
                                observed.row["limit"] = "run_timeout"
                            raise TimeoutError("run() stream timeout exceeded")
                        with fail_after(remaining) as scope:
                            if observed:
                                observed.total = scope
                            chunk = await stream_iter.__anext__()
                    else:
                        chunk = await stream_iter.__anext__()
                except StopAsyncIteration:
                    break
                if observed:
                    observed.run.check()
                yield chunk
    finally:
        _unwinding = sys.exc_info()[1] is not None
        try:
            await agen.aclose()
        except Exception as close_exc:
            logger.debug("run: inner stream aclose() raised during cleanup: %r", close_exc)
        except BaseException as close_exc:
            if not _unwinding:
                raise
            logger.debug(
                "run: inner stream aclose() raised %r while another exception was already "
                "propagating; suppressing the secondary cleanup failure",
                close_exc,
            )


def _stalled_worker_context(api_call) -> str:
    """Identify a stalled worker using only generated values.

    Model and provider are caller-configured and stay out of this line; the
    API hooks already report them per branch. Read defensively: this runs on
    the failure path, where raising would replace the stall report.
    """
    call_id = getattr(api_call, "id", None)
    return f"call={call_id}" if call_id else "worker unidentified"


async def _stream_with_liveness(
    model,
    kw: dict,
    stream_deadline: float | None,
    liveness_timeout: float | None,
    api_call_holder: list,
    max_attempts: int = 2,
    *,
    idle_timeout: float | None = None,
    continuation: str | None = None,
) -> AsyncGenerator:
    """Enforce first-output and between-chunk worker liveness windows.

    See docs/internals/providers.md#run-worker-liveness-watchdog for the retry
    and deadline-interaction contract. ``api_call_holder`` is a caller-owned
    list; the winning attempt's ``api_call`` is recorded at index 0. A
    ``continuation`` given here replaces the one each created call records.
    """
    liveness_timeout = liveness_timeout if liveness_timeout and liveness_timeout > 0 else None
    idle_timeout = idle_timeout if idle_timeout and idle_timeout > 0 else None

    if liveness_timeout is None and idle_timeout is None:
        api_call = await model.create_event(**kw)
        if continuation is not None:
            api_call.metadata["continuation"] = continuation
        api_call_holder.append(api_call)
        agen = _stream_with_deadline(model, api_call, stream_deadline)
        try:
            async for chunk in agen:
                yield chunk
        finally:
            # Explicit close: GeneratorExit at `yield chunk` doesn't implicitly close `agen`.
            _unwinding = sys.exc_info()[1] is not None
            try:
                await agen.aclose()
            except Exception as close_exc:
                logger.debug(
                    "run: liveness watchdog passthrough agen.aclose() raised during cleanup: %r",
                    close_exc,
                )
            except BaseException as close_exc:
                if not _unwinding:
                    raise
                logger.debug(
                    "run: liveness watchdog passthrough agen.aclose() raised %r "
                    "while another exception was already propagating; "
                    "suppressing the secondary cleanup failure",
                    close_exc,
                )
        return

    # A first-output miss is safe to retry because nothing escaped the stream.
    # Once any chunk is yielded, the idle path below always fails immediately.
    attempts = max_attempts if liveness_timeout is not None else 1
    for attempt in range(attempts):
        api_call = await model.create_event(**kw)
        if continuation is not None:
            api_call.metadata["continuation"] = continuation
        if api_call_holder:
            api_call_holder[0] = api_call
        else:
            api_call_holder.append(api_call)

        start = _flow_observer.get()
        watch = start("stream") if start is not None else None
        agen = _stream_with_deadline(
            model, api_call, stream_deadline, **({"watch": watch} if watch else {})
        )
        stream_iter = agen.__aiter__()

        is_liveness_boundary = False
        try:
            if liveness_timeout is None:
                first_chunk = await stream_iter.__anext__()
            else:

                def first_output_bound(now: float) -> tuple[bool, float]:
                    # How long the first output may take from *now*, and whether that bound
                    # is liveness's: liveness "owns" the timeout only when it's the tighter
                    # bound; otherwise this is the caller's total-stream deadline.
                    if stream_deadline is None:
                        return True, liveness_timeout
                    remaining = stream_deadline - now
                    return liveness_timeout < remaining, max(0.0, min(liveness_timeout, remaining))

                is_liveness_boundary, wait_for = first_output_bound(current_time())

                def _time_from_admission(admitted: bool, watch=watch) -> None:
                    # Called by the CLI spawn (lionhub.providers._subagent_admission, through
                    # the context set below) when a worker starts waiting for a machine-wide
                    # slot and when it is admitted. Only the caller's own deadline runs during
                    # the wait; the window for the first output opens at admission, and so does
                    # the answer to whether a timeout is the worker's silence (retried below)
                    # or the caller's deadline (raised).
                    nonlocal is_liveness_boundary
                    if not admitted:
                        is_liveness_boundary = False
                        scope.deadline = math.inf if stream_deadline is None else stream_deadline
                        if watch:
                            watch.watch = (scope, "run_timeout")
                        return
                    now = current_time()
                    is_liveness_boundary, bound = first_output_bound(now)
                    scope.deadline = now + bound
                    if watch:
                        watch.watch = (
                            scope,
                            "first_output" if is_liveness_boundary else "run_timeout",
                        )

                with fail_after(wait_for) as scope:
                    if watch:
                        watch.watch = (
                            scope,
                            "first_output" if is_liveness_boundary else "run_timeout",
                        )
                        watch.retryable = attempt < attempts - 1
                    with _on_subagent_admission(_time_from_admission):
                        first_chunk = await stream_iter.__anext__()
        except StopAsyncIteration:
            # Zero chunks is a legitimate empty completion, not a hang.
            return
        except TimeoutError as exc:
            try:
                await agen.aclose()
            except Exception as close_exc:
                logger.debug(
                    "run: liveness watchdog agen.aclose() raised during cleanup: %r",
                    close_exc,
                )
            if watch and watch.row["limit"] != "first_output":
                raise
            if liveness_timeout is None or not is_liveness_boundary:
                raise
            stalled = _stalled_worker_context(api_call)
            if attempt == attempts - 1:
                raise WorkerLivenessError(
                    f"worker produced no first stream output within "
                    f"{liveness_timeout:.0f}s across {attempts} attempt(s) "
                    f"[{stalled}]",
                    reason="worker.no_first_output",
                ) from exc
            logger.warning(
                "run: no first stream output within %.0fs (attempt %d/%d) [%s]; "
                "retrying worker subprocess",
                liveness_timeout,
                attempt + 1,
                attempts,
                stalled,
            )
            continue
        except BaseException:
            # Cancellation/GeneratorExit can land before the first chunk arrives,
            # before the post-yield finally below runs — close explicitly here too.
            _unwinding = sys.exc_info()[1] is not None
            try:
                await agen.aclose()
            except Exception as close_exc:
                logger.debug(
                    "run: liveness watchdog agen.aclose() raised during first-chunk cleanup: %r",
                    close_exc,
                )
            except BaseException as close_exc:
                if not _unwinding:
                    raise
                logger.debug(
                    "run: liveness watchdog agen.aclose() raised %r while "
                    "another exception was already propagating; suppressing "
                    "the secondary cleanup failure",
                    close_exc,
                )
            raise
        else:
            try:
                yield first_chunk
                if idle_timeout is None:
                    async for chunk in agen:
                        yield chunk
                else:
                    while True:
                        remaining_to_deadline = (
                            stream_deadline - current_time()
                            if stream_deadline is not None
                            else None
                        )
                        # As for first output, the tighter bound owns the
                        # failure. Equality belongs to the overall deadline.
                        is_idle_boundary = (
                            remaining_to_deadline is None or idle_timeout < remaining_to_deadline
                        )
                        wait_for = (
                            idle_timeout
                            if remaining_to_deadline is None
                            else max(0.0, min(idle_timeout, remaining_to_deadline))
                        )
                        try:
                            with fail_after(wait_for) as scope:
                                if watch:
                                    watch.watch = (
                                        scope,
                                        "idle" if is_idle_boundary else "run_timeout",
                                    )
                                chunk = await stream_iter.__anext__()
                        except StopAsyncIteration:
                            break
                        except TimeoutError as exc:
                            if not is_idle_boundary or (watch and watch.row["limit"] != "idle"):
                                raise
                            raise WorkerLivenessError(
                                f"worker produced no stream output for "
                                f"{idle_timeout:.0f}s after partial output",
                                reason="worker.stream_idle",
                            ) from exc
                        yield chunk
            finally:
                # Same explicit-close reasoning as the passthrough branch above.
                _unwinding = sys.exc_info()[1] is not None
                try:
                    await agen.aclose()
                except Exception as close_exc:
                    logger.debug(
                        "run: liveness watchdog passthrough agen.aclose() raised "
                        "during cleanup: %r",
                        close_exc,
                    )
                except BaseException as close_exc:
                    if not _unwinding:
                        raise
                    logger.debug(
                        "run: liveness watchdog passthrough agen.aclose() raised %r "
                        "while another exception was already propagating; "
                        "suppressing the secondary cleanup failure",
                        close_exc,
                    )
            return


async def _stream_resending_unheld_session(
    model,
    kw: dict,
    stream_deadline: float | None,
    liveness_timeout: float | None,
    api_call_holder: list,
    *,
    idle_timeout: float | None = None,
) -> AsyncGenerator:
    """``_stream_with_liveness``, with one more send for a restored session the CLI does not hold.

    A turn that resumes a session carries only its new instruction. A branch restored from a
    snapshot resumes the id the snapshot stored, which no stream in this process has reported,
    and the CLI keeps its sessions on its own disk, which a saved branch outlives: it can refuse
    that id before producing any output. The branch still holds the whole history in
    ``kw["messages"]``, so the turn is sent once more with no id and that history. The endpoint
    drops the refused id, so the session the CLI starts for the second send, which its first
    event reports, is the one later turns resume. A refusal of an id a stream in this process
    reported is raised as it is, and so is any other failure and a failure of the second send.

    While the first send can still be refused, its chunks are held until one is neither a usage
    ``result`` nor an ``error``, then released in order. A refused send reaches neither the branch,
    the stream buffer nor this generator's consumer; the model's per-chunk hooks do see its chunks.
    """
    endpoint = model.endpoint
    # The id the turn resumes must be the one the model holds, which run() sets ``kw["resume"]``
    # from, and no stream in this process may have reported it.
    restored = (
        isinstance(endpoint, AgenticEndpoint)
        and kw.get("resume") is not None
        and endpoint.reported_session_id is None
        and model.provider_session_id == kw["resume"]
    )
    for attempt in range(2):
        holding = attempt == 0 and restored
        held: list = []
        stream = _stream_with_liveness(
            model,
            kw,
            stream_deadline,
            liveness_timeout,
            api_call_holder,
            idle_timeout=idle_timeout,
            # The second send is the turn the CLI refused to resume, sent with the whole history.
            continuation="resume_failed" if attempt else None,
        )
        refused = False
        try:
            async for chunk in stream:
                if holding:
                    if chunk.type == "error" and _UNHELD_SESSION_TEXT in str(chunk.content).lower():
                        refused = True
                        break
                    held.append(chunk)
                    if chunk.type in ("result", "error"):
                        continue
                    holding = False
                    while held:
                        yield held.pop(0)
                    continue
                yield chunk
        except Exception as exc:
            if not (holding and _UNHELD_SESSION_TEXT in str(exc).lower()):
                # Not a refusal: what the send produced before it failed is still its output.
                while held:
                    yield held.pop(0)
                raise
            refused = True
        finally:
            _unwinding = sys.exc_info()[1] is not None
            try:
                await stream.aclose()
            except Exception as close_exc:
                logger.debug("run: resend stream.aclose() raised during cleanup: %r", close_exc)
            except BaseException as close_exc:
                if not _unwinding:
                    raise
                logger.debug(
                    "run: resend stream.aclose() raised %r while another exception was "
                    "already propagating; suppressing the secondary cleanup failure",
                    close_exc,
                )
        if not refused:
            # The send ended with only result and error chunks held.
            while held:
                yield held.pop(0)
            return
        logger.warning(
            "run: the CLI holds no session for the saved id; sending the turn again with the "
            "whole history"
        )
        kw.pop("resume", None)
        endpoint.session_id = None
        api_call_holder.clear()


def _continues_natively(endpoint) -> bool:
    """Whether a request to ``endpoint`` may carry the session id the model holds.

    An agentic endpoint that does not continue natively is sent the whole conversation instead.
    """
    return not isinstance(endpoint, AgenticEndpoint) or endpoint.continues_natively


def _session_to_resume(branch, held: str) -> str | None:
    """``held``, the session id ``branch``'s model holds, or None when that session is the one of
    another branch sharing the model. One that is no branch's yet becomes this branch's."""
    endpoint = branch.chat_model.endpoint
    return endpoint._claim_session(branch.id) if isinstance(endpoint, AgenticEndpoint) else held


# Result-chunk metadata fields some CLI providers (codex) emit as a per-turn
# delta rather than a running total; providers emitting one result chunk per
# call sum correctly here too since there's nothing else to add.
_RESULT_META_DELTA_KEYS = ("total_cost_usd", "num_turns")


def _accumulate_result_meta(result_meta: dict, metadata: dict) -> None:
    """Merge a "result" chunk's metadata into the in-progress accumulator.

    Numeric usage/cost/turn fields are summed -- including the parts of the
    nested ``usage.cache_creation`` cache-write lifetime map, which a provider
    may split across chunks; everything else is overwritten with the latest
    value. Each chunk's own split is read with
    ``service.accounts._usage_shape.cache_write_split`` against that chunk's own
    cache-write total, so a sequence of chunks gives the same answer a single
    report with the summed counts would give. See the cache-write lifetime
    rule in docs/internals/core.md (``session/``).
    """
    for key, value in metadata.items():
        if key == "usage" and isinstance(value, dict):
            usage = result_meta.setdefault("usage", {})
            for uk, uv in value.items():
                if uk == "cache_creation":
                    if uv is None:
                        # Like an absent key: this chunk states no split.
                        continue
                    # The cache-write lifetime split is a nested map: one
                    # result chunk may report the five-minute writes and the
                    # next the one-hour writes, so its parts are summed like
                    # the flat counters rather than replaced. The chunk's own
                    # split is first read against that chunk's own total with
                    # the shared rule; a chunk whose split is not a valid one,
                    # a value that is not a mapping included, leaves the merged
                    # part uncertifiable (None), which the reader rejects. A
                    # chunk with no split adds no part.
                    merged = usage.setdefault(uk, {})
                    if not isinstance(merged, dict):
                        usage[uk] = merged = {}
                    chunk_split = cache_write_split(value)
                    for index, lifetime in enumerate(CACHE_WRITE_LIFETIMES):
                        if merged.get(lifetime) is None and lifetime in merged:
                            continue  # an earlier chunk already broke this part
                        part = chunk_split[index] if chunk_split is not None else None
                        if part is None:
                            merged[lifetime] = None
                        elif isinstance(merged.get(lifetime), int):
                            merged[lifetime] = merged[lifetime] + part
                        else:
                            merged[lifetime] = part
                elif isinstance(uv, (int, float)) and not isinstance(uv, bool):
                    previous = usage.get(uk, 0)
                    if isinstance(previous, (int, float)) and not isinstance(previous, bool):
                        usage[uk] = previous + uv
                    # Otherwise an earlier chunk reported this counter as a
                    # non-count; it stays as reported, so the reader still
                    # rejects it instead of reading a later count alone.
                else:
                    usage[uk] = uv
        elif (
            key in _RESULT_META_DELTA_KEYS
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        ):
            result_meta[key] = result_meta.get(key, 0) + value
        else:
            result_meta[key] = value


async def run(
    branch: Branch,
    instruction: JsonValue | Instruction,
    param: RunParam,
) -> AsyncGenerator[RoledMessage]:
    """Stream a CLI-backed model turn, yielding Instruction/AssistantResponse/ActionRequest/ActionResponse messages.

    Emits at most one terminal signal (RunEnd or RunFailed) per call when an
    observer is attached; see docs/internals/providers.md#run-lifecycle-signal-ordering.
    """
    warn_removed("operation-module", name="run", method="run")
    given = not param._is_sentinel(param.imodel)
    model = param.imodel if given else branch.chat_model
    if not model.is_cli:
        provider = getattr(model.endpoint.config, "provider", "unknown")
        raise ValueError(
            f"run operation only supports CLI endpoints, but got provider={provider!r}. "
            "Use one of the CLI endpoint prefixes: claude_code, codex, gemini-cli, pi. "
            "Did you mean 'gemini-cli/<model>' instead of 'gemini/<model>'? "
            "The 'gemini' prefix routes to the REST API, not the local Gemini CLI."
        )
    if given:
        # Only after the check: a caller that catches the refusal keeps the model it had.
        branch.chat_model = model

    import time as _time  # noqa: PLC0415

    # Built synchronously, no I/O — the origin guard below needs it before any
    # other awaited operation for this turn.
    ins = _build_instruction(branch, instruction, param)

    from lionagi.session._lifecycle_ctx import suppress_lifecycle_var

    _suppress_lifecycle = suppress_lifecycle_var.get()
    has_observer = branch._observer is not None and not _suppress_lifecycle

    _run_exc: BaseException | None = None
    _terminal_emitted: bool = False
    _api_call_started: bool = False
    _t0_run = _time.monotonic()

    try:
        # Must run first, before context providers / RunStart / any commit or
        # yield: a rejection here must leave no lifecycle trace beyond itself.
        # See docs/internals/providers.md#run-lifecycle-signal-ordering.
        _turn_origin_token = consume_turn_origin(param.turn_origin)
        if _turn_origin_token is not None and branch._hooks is not None:
            from lionagi.hooks.bus import HookPoint

            _prompt = ins.rendered
            if not isinstance(_prompt, str):
                _prompt = str(_prompt)
            try:
                await branch._hooks.emit(
                    HookPoint.USER_PROMPT_SUBMIT,
                    session_id=str(branch._owning_session_id or branch.id),
                    branch_id=str(branch.id),
                    prompt=_prompt,
                    model=getattr(branch.chat_model, "model_name", None) or "",
                    permission_mode="default",
                )
            except GeneratorExit:
                raise
            except BaseException as _exc:
                _run_exc = _exc
                raise

        if has_observer:
            from lionagi.session.signal import RunStart

            try:
                await branch.emit(RunStart())
            except Exception:
                logger.exception(
                    "run: observer raised during RunStart emission; run proceeds normally"
                )

        provider_ins, context_report = await _apply_context_providers(
            branch, instruction, param, ins=ins
        )
        ins, kw, _ = _prepare_run_kwargs(
            branch,
            instruction,
            param,
            ins=provider_ins or ins,
            context_blocks=context_report.blocks if context_report else None,
            include_cache_view=False,
        )

        # Committed before yielding: a consumer receiving this Instruction must
        # find it already in branch.messages, not merely in flight.
        await branch.msgs.a_add_message(instruction=ins)

        yield ins

        held = branch.chat_model.provider_session_id
        if (
            held is not None
            and _continues_natively(branch.chat_model.endpoint)
            # a session the caller named is the one to resume
            and "resume" not in kw
            and "session_id" not in kw
        ):
            # Named as None, so that the model does not put the other branch's session in.
            kw["resume"] = _session_to_resume(branch, held)

        model = branch.chat_model
        endpoint = model.endpoint
        bfp = None
        buffer_enabled = False

        if param.stream_persist:
            # snapshot_dir for find_branch() lookups; persist_dir for the live JSONL
            # buffer. Written before the stream starts so a mid-turn kill still
            # leaves a resumable checkpoint; the finally block overwrites it on exit.
            snapshot_dir = param.snapshot_dir or param.persist_dir
            await _write_branch_snapshot(branch, snapshot_dir)

            try:
                bfp = await acreate_path(
                    param.persist_dir,
                    str(branch.id) + ".buffer.jsonl",
                    file_exist_ok=True,
                )
                buffer_enabled = True
            except OSError:
                logger.warning("run: live stream buffer unavailable; continuing without it")

        thinking_parts: list[str] = []
        text_parts: list[str] = []
        # Provider-reported usage from the terminal "result" chunk, stamped onto
        # the final AssistantResponse (re-tokenizing history undercounts tool turns).
        result_meta: dict = {}
        # Whole-call accumulator, never cleared (unlike result_meta, which resets
        # per flush): codex splits one run() into multiple flush windows with
        # marginal per-window deltas, so API_POST_CALL must sum every window.
        _total_usage_meta: dict = {}
        last_usage: dict | None = None

        async def _flush_response(*, tool_call: bool | None = None) -> AssistantResponse | None:
            if not text_parts:
                return None
            text = "".join(text_parts)
            metadata: dict = {}
            # A partial flush on error cannot establish how the reply ended.
            if tool_call is not None and (not text or text.isspace()):
                metadata["reply_evidence"] = {"text_present": True, "tool_call": tool_call}
            if thinking_parts:
                metadata["thinking"] = "\n".join(thinking_parts)
            if result_meta:
                metadata["model_response"] = dict(result_meta)
                # Clear after stamping: a later flush in the same run() call must
                # not restamp already-recorded usage and double-count it.
                result_meta.clear()
            res = AssistantResponse(
                content=AssistantResponseContent(assistant_response=text),
                sender=branch.id,
                recipient=branch.user or "user",
            )
            if metadata:
                res.metadata.update(metadata)
            await branch.msgs.a_add_message(assistant_response=res)
            text_parts.clear()
            thinking_parts.clear()
            return res

        pending_requests: dict[str, ActionRequest] = {}

        # CLI providers don't consume timeout; None/0/negative disables enforcement.
        _timeout = kw.pop("timeout", None)
        _stream_deadline: float | None = None
        if isinstance(_timeout, int | float) and _timeout > 0:
            _stream_deadline = current_time() + float(_timeout)

        prepare_request = getattr(endpoint, "prepare_run_request", None)
        if callable(prepare_request):
            prepare_request(kw, stream_timeout=_timeout if _stream_deadline is not None else None)

        # Explicit values always honored; absent values fall back to configured
        # defaults only for endpoints declaring streams_first_output_early. A
        # buffered transport would otherwise misdiagnose a healthy long call.
        _liveness_timeout_explicit = "liveness_timeout" in kw
        _liveness_timeout = kw.pop("liveness_timeout", None)
        _idle_timeout_explicit = "idle_timeout" in kw
        _idle_timeout = kw.pop("idle_timeout", None)
        _streams_output_early = getattr(endpoint, "streams_first_output_early", False)
        if _streams_output_early and (
            (_liveness_timeout is None and not _liveness_timeout_explicit)
            or (_idle_timeout is None and not _idle_timeout_explicit)
        ):
            from lionagi.config import settings as _app_settings  # noqa: PLC0415

            _set = [
                name
                for name in ("LIONAGI_WORKER_LIVENESS_TIMEOUT", "LIONAGI_WORKER_IDLE_TIMEOUT")
                if name in _app_settings.model_fields_set
            ]
            if _set:
                warn_removed("run-timeouts", passed_on=True, names=" and ".join(_set))
            if _liveness_timeout is None and not _liveness_timeout_explicit:
                _liveness_timeout = _app_settings.LIONAGI_WORKER_LIVENESS_TIMEOUT
            if _idle_timeout is None and not _idle_timeout_explicit:
                _idle_timeout = _app_settings.LIONAGI_WORKER_IDLE_TIMEOUT
        if not isinstance(_liveness_timeout, int | float) or _liveness_timeout <= 0:
            _liveness_timeout = None
        if not isinstance(_idle_timeout, int | float) or _idle_timeout <= 0:
            _idle_timeout = None

        kw["stream"] = True
        _api_call_holder: list = []
        await emit_api_pre_call(branch, model)
        _api_call_started = True
        stream_gen = _stream_resending_unheld_session(
            model,
            kw,
            _stream_deadline,
            _liveness_timeout,
            _api_call_holder,
            idle_timeout=_idle_timeout,
        )
        _stream_gen_closed = False
        _own_tools_said = False

        async def _close_stream_gen() -> None:
            """Close once so call-final metadata exists before response persistence."""
            nonlocal _stream_gen_closed
            if _stream_gen_closed:
                return
            _stream_gen_closed = True
            _unwinding = sys.exc_info()[1] is not None
            try:
                await stream_gen.aclose()
            except Exception as _close_exc:
                logger.debug("run: stream_gen.aclose() raised during cleanup: %r", _close_exc)
            except BaseException as _close_exc:
                if not _unwinding:
                    raise
                logger.debug(
                    "run: aclose() raised %r while another exception was already "
                    "propagating; suppressing the secondary cleanup failure",
                    _close_exc,
                )

        try:
            try:
                if buffer_enabled:
                    try:
                        async with await anyio.open_file(bfp, "w"):
                            pass
                    except OSError:
                        buffer_enabled = False
                        logger.warning("run: live stream buffer unavailable; continuing without it")
                async for chunk in stream_gen:
                    # The buffer holds the chunks this loop reads, so a send the stream
                    # discards (see _stream_resending_unheld_session) never reaches it.
                    if buffer_enabled:
                        try:
                            await _append_chunk(bfp, chunk)
                        except OSError:
                            buffer_enabled = False
                            logger.warning(
                                "run: live stream buffer unavailable; continuing without it"
                            )
                    if branch._hooks is not None:
                        await emit_api_stream_chunk(branch, model, chunk)
                    match chunk.type:
                        case "system":
                            if sid := chunk.metadata.get("session_id"):
                                with _in_conversation(branch.id):
                                    endpoint.session_id = sid

                        case "thinking":
                            if chunk.content:
                                thinking_parts.append(chunk.content)

                        case "text":
                            if chunk.content:
                                text_parts.append(chunk.content)

                        case "tool_use":
                            if not _own_tools_said:
                                _own_tools_said = True
                                warn_removed("run-own-tools", passed_on=True)
                            if res := await _flush_response(tool_call=True):
                                _check_control(branch)
                                yield res

                            act_req = branch.msgs.create_action_request(
                                function=chunk.tool_name or "",
                                arguments=chunk.tool_input or {},
                                sender=branch.id,
                                recipient=branch.user or "user",
                            )
                            if chunk.tool_id:
                                pending_requests[chunk.tool_id] = act_req
                            await branch.msgs.a_add_message(action_request=act_req)
                            _check_control(branch)
                            yield act_req

                        case "tool_result":
                            orig_req = (
                                pending_requests.pop(chunk.tool_id, None) if chunk.tool_id else None
                            )
                            if orig_req is None:
                                continue

                            act_res = branch.msgs.create_action_response(
                                action_request=orig_req,
                                action_output=chunk.tool_output,
                                sender=branch.user or "user",
                                recipient=branch.id,
                            )
                            if chunk.is_error:
                                act_res.metadata["is_error"] = True
                            await branch.msgs.a_add_message(
                                action_request=orig_req,
                                action_output=chunk.tool_output,
                                action_response=act_res,
                                sender=branch.user or "user",
                                recipient=branch.id,
                            )
                            _check_control(branch)
                            yield act_res

                        case "result":
                            if chunk.metadata:
                                _accumulate_result_meta(result_meta, chunk.metadata)
                                _accumulate_result_meta(_total_usage_meta, chunk.metadata)
                                if isinstance(_total_usage_meta.get("usage"), dict):
                                    last_usage = dict(_total_usage_meta["usage"])

                        case "error":
                            # Only metadata={"benign_eos": True} marks a resumed-session
                            # end-of-stream; any other error chunk is a real failure.
                            if chunk.metadata.get("benign_eos"):
                                logger.debug(
                                    "run: provider end-of-stream sentinel received, "
                                    "ending stream cleanly"
                                )
                                break
                            # A reconnect notice is the provider CLI retrying its own
                            # dropped stream: the process is still running and will
                            # either resume emitting events or produce a real terminal
                            # error, so the run keeps consuming instead of raising.
                            if chunk.metadata.get("reconnect_notice"):
                                logger.warning(
                                    "run: provider reconnecting mid-stream (%s); "
                                    "continuing to consume",
                                    chunk.content,
                                )
                                continue
                            # Persist text already delivered before a late failure destroys it.
                            if res := await _flush_response():
                                yield res
                            content = chunk.content or "(empty error)"
                            # A turn the provider found empty is typed by the chunk's own marker,
                            # never by matching its text.
                            if chunk.metadata.get("empty_turn"):
                                raise ProviderEmptyTurnError(
                                    content, stderr_tail=chunk.metadata.get("stderr_tail") or ""
                                )
                            raise classify_provider_error(
                                content, status=chunk.metadata.get("error_status")
                            )

                # A benign provider sentinel exits the loop before the wrapper
                # naturally exhausts. Close it now: iModel stamps exact-call
                # served-model evidence in its stream finally, and the final
                # AssistantResponse below must serialize only after that stamp.
                await _close_stream_gen()
                if res := await _flush_response(tool_call=False):
                    _final_api_call = _api_call_holder[0] if _api_call_holder else None
                    if _final_api_call is not None and hasattr(_final_api_call, "to_dict"):
                        call_meta = Note.from_dict(_final_api_call.to_dict())
                        call_meta.pop(["execution", "response"], None)
                        res.metadata["api_call_meta"] = call_meta.to_dict()
                        res.metadata.update(_turn_continuation(_final_api_call))
                    _check_control(branch)
                    yield res
            except _StopStream:
                pass
            except GeneratorExit:
                # Consumer abandoned the generator (break / aclose()).  Classify
                # as RunEnd (clean abandonment).  The outer finally will emit the
                # terminal signal; re-raise here so the outer try sees it too.
                raise
            except RuntimeError as _exc:
                # ProviderError is a RuntimeError subclass — avoid double-wrapping; re-raise if already classified.
                # A write the store refused in compatibility mode is no provider failure, and keeps
                # its type (ADR-0128 D6).
                from lionagi._provider_errors import ProviderError
                from lionagi._state_refusal import StateCompatibilityRefused

                if isinstance(_exc, StateCompatibilityRefused):
                    _run_exc = _exc
                    raise
                # Persist text already delivered before the failure, as the error-chunk path
                # does: a worker that stalls after partial output raises here, not there.
                if res := await _flush_response():
                    yield res
                if isinstance(_exc, ProviderError):
                    _run_exc = _exc
                    raise
                classified = classify_provider_error(str(_exc))
                _run_exc = classified
                raise classified from _exc
            except BaseException as _exc:
                _run_exc = _exc
                raise
        finally:
            # Explicit close on ANY exit cascades down to the subprocess reader and
            # terminates the process group instead of leaking it. The close chain
            # can raise CancelledError (a BaseException `except Exception` won't
            # catch) — preserve whatever exception is already propagating instead
            # of letting a secondary cleanup failure replace it.
            await _close_stream_gen()
            if param.stream_persist:
                snapshot_dir = param.snapshot_dir or param.persist_dir
                await _write_branch_snapshot(branch, snapshot_dir)
                if bfp is not None:
                    bfp_path = anyio.Path(bfp)
                    if await bfp_path.exists():
                        await bfp_path.unlink()

    except GeneratorExit:
        # Never suppressed — emit RunEnd then re-raise for runtime teardown.
        await branch.drain_signals()
        if has_observer and not _terminal_emitted:
            _terminal_emitted = True
            try:
                from lionagi.session.signal import build_run_end

                duration_ms = (_time.monotonic() - _t0_run) * 1000.0
                await branch.emit(build_run_end(branch, duration_ms=duration_ms))
            except Exception:
                logger.exception("run: observer raised during RunEnd emission on GeneratorExit")
        raise
    except BaseException as _exc:
        # Catches anything the more specific handlers above didn't classify;
        # without this the finally below would emit a false RunEnd instead of RunFailed.
        if _run_exc is None:
            _run_exc = _exc
        raise
    finally:
        # _terminal_emitted guards double emission on Python <3.11, where finally also runs after GeneratorExit.
        await branch.drain_signals()

        if _api_call_started:
            _terminal_api_call = _api_call_holder[0] if _api_call_holder else None
            await emit_api_post_call(
                branch,
                branch.chat_model,
                _terminal_api_call,
                error=_run_exc,
                tokens=last_usage,
            )

        if has_observer and not _terminal_emitted:
            _terminal_emitted = True
            try:
                if _run_exc is None:
                    from lionagi.session.signal import build_run_end

                    duration_ms = (_time.monotonic() - _t0_run) * 1000.0
                    await branch.emit(build_run_end(branch, duration_ms=duration_ms))
                else:
                    from lionagi.session.signal import RunFailed

                    await branch.emit(RunFailed(data=_run_exc))
            except GeneratorExit:
                raise
            except Exception:
                logger.exception(
                    "run: observer raised during lifecycle signal emission; "
                    "run outcome is preserved"
                )


def _promote_to_run_param(chat_param: ChatParam) -> RunParam:
    if isinstance(chat_param, RunParam):
        return chat_param
    kw = {k: getattr(chat_param, k) for k in ChatParam.field_names()}
    return RunParam(**kw)


async def run_and_collect(
    branch: Branch,
    instruction: JsonValue | Instruction,
    chat_param: ChatParam,
    parse_param: ParseParam | None = None,
    clear_messages: bool = False,
    skip_validation: bool = False,
) -> Any:
    """Middle-protocol implementation for CLI endpoints: stream via run(), accumulate assistant text, optionally parse."""
    warn_removed("operation-module", name="run_and_collect", method="operate")
    if clear_messages:
        branch.msgs.clear_messages()

    run_param = _promote_to_run_param(chat_param)

    all_texts: list[str] = []
    ins_msg = None
    reply_msg = None
    try:
        async for msg in run(branch, instruction, run_param):
            if isinstance(msg, Instruction) and ins_msg is None:
                ins_msg = msg
            if isinstance(msg, AssistantResponse):
                reply_msg = msg
                text = msg.response or ""
                if text:
                    all_texts.append(text)
    except ProviderError as exc:
        # run() flushes the text into the branch before a provider error leaves it; the
        # error carries it too, so a caller holding only the exception can still
        # deliver what the turn produced.
        if all_texts and exc.partial_text is None:
            exc.partial_text = "\n\n".join(all_texts)
        raise

    if not all_texts:
        return None

    full_text = "\n\n".join(all_texts)

    if skip_validation:
        return full_text

    if parse_param is None or parse_param.response_format is None:
        return full_text

    from ..parse.parse import _keep_repair_responses, _try_propagate_structure
    from ..parse.parse import parse as _parse

    ins_content = getattr(ins_msg, "content", None) if ins_msg is not None else None
    parse_param = _try_propagate_structure(ins_content, parse_param)

    repairs: list[Any] = []
    try:
        out = await _parse(branch, full_text, parse_param, repair_responses=repairs)
    except (ValueError, InputTokenCapError):
        await _keep_repair_responses(branch, reply_msg, repairs)
        raise
    await _keep_repair_responses(branch, reply_msg, repairs)
    return out
