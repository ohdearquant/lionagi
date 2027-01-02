"""An answer that comes as a stream is the answer that would have come whole, given part by part as well
(ADR-0159 D12). Every case runs against every backend of the conformance suite."""

import asyncio
import json

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from lionagi.backends import _call as _call_mod
from lionagi.backends._transport import _Cleaned, _redact, _windows
from lionagi.runtime.actor import Message
from lionagi.runtime.parts import AnswerPart
from tests.wire import answer_with

from .test_conformance import BACKENDS, Drop, Put, _Clock

TEXT = "The first line,\nthen a second with caf\u00e9, \u4f60\u597d and a \u2028 in it."
CALLS = [("call_1", "put", {"name": "w1"}), ("call_2", "drop", {"name": "w0"})]


def pieces(text, size=7):
    return [text[i : i + size] for i in range(0, len(text), size)]


def chat_events(body):
    (choice,) = body["choices"]
    message, top = choice["message"], {"object": "chat.completion.chunk", "usage": None}
    rest = {k: v for k, v in body.items() if k not in ("choices", "usage")}

    def chunk(delta, finish=None):
        return {
            **rest,
            **top,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }

    yield chunk({"role": "assistant", "content": ""})
    for text in pieces(message["content"] or ""):
        yield chunk({"content": text})
    for at, call in enumerate(message.get("tool_calls") or []):
        told = {"name": call["function"]["name"], "arguments": ""}
        first = {"index": at, "id": call["id"], "type": "function", "function": told}
        yield chunk({"tool_calls": [first]})
        for text in pieces(call["function"]["arguments"], 3):
            yield chunk({"tool_calls": [{"index": at, "function": {"arguments": text}}]})
    yield chunk({}, choice["finish_reason"])
    if "usage" in body:
        yield {**rest, **top, "choices": [], "usage": body["usage"]}
    yield "[DONE]"


def responses_events(body):
    yield {"type": "response.created", "response": {**body, "status": "in_progress", "output": []}}
    for at, item in enumerate(body["output"]):
        for part in item.get("content", []):
            for text in pieces(part["text"]):
                yield {"type": "response.output_text.delta", "output_index": at, "delta": text}
    yield {"type": f"response.{body['status']}", "response": body}


def gemini_events(body):
    (candidate,) = body["candidates"]
    rest = {k: v for k, v in body.items() if k not in ("candidates", "usageMetadata")}
    sent = []
    for part in candidate["content"]["parts"]:
        sent += [{"text": t} for t in pieces(part["text"])] if "text" in part else [part]
    for at, part in enumerate(sent or [None]):
        content = {"role": "model", "parts": [part] if part else []}
        piece = {"content": content, "index": 0}
        usage = body.get("usageMetadata")
        if at == max(len(sent) - 1, 0):
            piece["finishReason"] = candidate["finishReason"]
        elif usage:
            usage = {**usage, "candidatesTokenCount": 1}
        yield {**rest, "candidates": [piece], **({"usageMetadata": usage} if usage else {})}


def messages_events(body):
    usage = body.get("usage")
    begun = {**body, "content": [], "stop_reason": None}
    yield {
        "type": "message_start",
        "message": {**begun, "usage": {**usage, "output_tokens": 1}} if usage else begun,
    }
    yield {"type": "ping"}
    for at, block in enumerate(body["content"]):
        if block["type"] == "text":
            empty = {**block, "text": ""}
            deltas = [{"type": "text_delta", "text": t} for t in pieces(block["text"])]
            if cited := block.get("citations"):
                empty["citations"] = []
                deltas += [{"type": "citations_delta", "citation": c} for c in cited]
        elif block["type"] == "thinking":
            empty = {**block, "thinking": "", "signature": ""}
            deltas = [{"type": "thinking_delta", "thinking": t} for t in pieces(block["thinking"])]
            deltas.append({"type": "signature_delta", "signature": block["signature"]})
        elif "input" not in block:
            empty, deltas = block, []
        else:
            empty = {**block, "input": {}}
            written = pieces(json.dumps(block["input"]), 3)
            deltas = [{"type": "input_json_delta", "partial_json": t} for t in ["", *written]]
        yield {"type": "content_block_start", "index": at, "content_block": empty}
        for delta in deltas:
            yield {"type": "content_block_delta", "index": at, "delta": delta}
        yield {"type": "content_block_stop", "index": at}
    told = {"usage": {"output_tokens": usage["output_tokens"]}} if usage else {}
    yield {"type": "message_delta", "delta": {"stop_reason": body["stop_reason"]}, **told}
    yield {"type": "message_stop"}


EVENTS = {
    "openai_responses": responses_events,
    "gemini": gemini_events,
    "anthropic": messages_events,
}


def events(backend, body):
    return list(EVENTS.get(backend.name, chat_events)(body))


def written(events):
    said = [e if isinstance(e, str) else json.dumps(e, ensure_ascii=False) for e in events]
    return [b": a comment\n\n", *(f"event: any\ndata: {line}\n\n".encode() for line in said)]


class Body(httpx.AsyncByteStream):
    """A body that comes chunk by chunk, and says whether it was closed before its end."""

    def __init__(self, chunks, then=None):
        self.chunks, self.then = chunks, then
        self.ended = self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.then is not None:
            await self.then()
        self.ended = True

    async def aclose(self):
        self.closed = True


def stream(chunks, then=None):
    return coming(Body(chunks, then))


def coming(body):
    kind = {"content-type": "text/event-stream; charset=utf-8"}
    return httpx.Response(200, headers=kind, stream=body)


async def broken():
    raise httpx.RemoteProtocolError("the peer closed the connection")


@pytest.fixture(params=BACKENDS, ids=lambda b: b.name)
def served(request, monkeypatch):
    """A backend, a way to answer its requests in order, and the requests."""
    backend, sent = request.param, []
    monkeypatch.setenv(backend.env, backend.key)
    monkeypatch.setattr(_call_mod, "asyncio", _Clock())

    def serve(*responses):
        left = list(responses)

        def answer(request):
            sent.append(request)
            return left.pop(0)

        answer_with(monkeypatch, answer)

    return backend, serve, sent


def ask(model, **given):
    return asyncio.run(model([Message("user", "hi")], **given))


def told(model):
    return {k: v for k, v in model.calls[-1].items() if k != "duration_api_ms"}


def joined(parts, attempt=1):
    return "".join(p.text for p in parts if p.attempt == attempt)


def bodies(b):
    cut = b.answer(TEXT, 40)
    b.cut(cut)
    return {
        "a text": (b.answer(TEXT, 40), ()),
        "no counts": (b.answer(TEXT, None), ()),
        "cut at the limit": (cut, ()),
        "calls after a text": (b.native(TEXT, CALLS, 40), (Put, Drop)),
        "calls alone": (b.native(None, CALLS, 40), (Put, Drop)),
        "a tag in the provider's markup": (
            b.answer('I do it. <\uff5cDSML\uff5c invoke name="lact a1>put(name=1)</lact>', 40),
            (),
        ),
    }


@pytest.mark.parametrize("case", list(bodies(BACKENDS[0])))
def test_a_streamed_answer_is_the_whole_one_given_in_parts(served, case):
    backend, serve, sent = served
    body, tools = bodies(backend)[case]
    serve(httpx.Response(200, json=body), stream(written(events(backend, body))))
    parts, models = [], [backend.make(retries=0, tools=tools) for _ in range(2)]
    whole, streamed = ask(models[0]), ask(models[1], on_part=parts.append)
    assert str(streamed) == str(whole) == joined(parts)
    for field in ("prompt_tokens", "cost", "limited"):
        assert getattr(streamed, field) == getattr(whole, field)
    envelopes = [told(model) for model in models]
    for envelope in envelopes:  # what names the shape it came in
        envelope.pop("object", None)
    assert envelopes[0] == envelopes[1]
    if case != "calls alone":
        assert len(parts) > 2
    plain, asked = (json.loads(request.content) for request in sent)
    asks = {k: asked.pop(k) for k in ("stream", "stream_options") if k in asked}
    assert plain == asked and (asks or ":streamGenerateContent?alt=sse" in str(sent[1].url))
    assert "stream" not in str(sent[0].url)


@pytest.mark.parametrize("served", [b for b in BACKENDS if b.name == "anthropic"], indirect=True)
def test_texts_that_stand_side_by_side_are_one_text(served):
    """An answer with citations comes as many blocks of one text, cut anywhere in a sentence."""
    backend, serve, _ = served
    search = {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "q"}}
    texts = [
        "I look.",
        search,
        "",
        "The sky",
        " is ",
        "blue",
        ".",
        search,
        "",
        search,
        "Done.",
        search,
    ]
    body = backend.answer("", 40)
    body["content"] = [{"type": "text", "text": t} if isinstance(t, str) else t for t in texts]
    serve(httpx.Response(200, json=body), stream(written(events(backend, body))))
    parts = []
    whole = ask(backend.make(retries=0))
    streamed = ask(backend.make(retries=0), on_part=parts.append)
    assert whole == streamed == joined(parts) == "I look.\nThe sky is blue.\nDone."


@pytest.mark.parametrize("served", [b for b in BACKENDS if b.name == "anthropic"], indirect=True)
def test_a_paused_turn_is_carried_on_from_what_was_streamed(served):
    backend, serve, sent = served
    search = {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "q"}}
    found = {"type": "web_search_tool_result", "tool_use_id": "s1", "content": [{"url": "u"}]}
    cited = {"type": "text", "text": "The sky", "citations": [{"url": "u"}, {"url": "v"}]}
    thinks = {"type": "thinking", "thinking": "I think of it", "signature": "signed"}
    text = {"type": "text", "text": "I look."}
    turns = [[thinks, text, search], [found, cited], [{"type": "text", "text": " is blue."}]]
    answers = [{**backend.answer("", 40), "content": turn} for turn in turns]
    for answer in answers[:2]:
        answer["stop_reason"] = "pause_turn"
    serve(
        *(httpx.Response(200, json=answer) for answer in answers),
        *(stream(written(events(backend, answer))) for answer in answers),
    )
    parts = []
    whole = ask(backend.make(retries=0))
    streamed = ask(backend.make(retries=0), on_part=parts.append)
    assert whole == streamed == joined(parts) == "I look.\nThe sky is blue."
    asked = [json.loads(request.content) for request in sent]
    assert all(body.pop("stream") for body in asked[3:]) and asked[:3] == asked[3:]
    assert [m["content"] for m in asked[2]["messages"][1:]] == turns[:2]


def test_an_answer_in_parts_is_asked_for_as_a_stream_whatever_extra_says(served):
    backend, serve, sent = served
    model = backend.make(retries=0, extra={"stream": False})
    serve(stream(written(events(backend, backend.answer(TEXT, 40)))))
    parts = []
    assert ask(model, on_part=parts.append) == TEXT == joined(parts)
    assert json.loads(sent[0].content)["stream"] is ("stream" in model._streamed)


def test_every_way_the_bytes_are_cut_reads_the_same(served):
    backend, serve, _ = served
    whole = b"".join(written(events(backend, backend.answer(TEXT, 40))))
    for size in (1, 5, 64, len(whole)):
        serve(stream([whole[i : i + size] for i in range(0, len(whole), size)]))
        parts = []
        assert ask(backend.make(retries=0), on_part=parts.append) == TEXT == joined(parts)


@pytest.mark.parametrize("breaks", ["the connection", "the stream", "an event"])
def test_an_answer_that_breaks_off_is_begun_again_under_a_higher_number(served, breaks):
    backend, serve, _ = served
    good = events(backend, backend.answer(TEXT, 40))
    begun = written(good[:5])
    if breaks == "an event":
        begun.append(b"data: {not json\n\n")
    first = stream(begun, broken if breaks == "the connection" else None)
    serve(first, stream(written(good)))
    parts, model = [], backend.make(retries=1)
    assert ask(model, on_part=parts.append) == TEXT == joined(parts, 2)
    assert joined(parts, 1) and TEXT.startswith(joined(parts, 1))
    assert [p.attempt for p in parts] == sorted(p.attempt for p in parts)
    assert model.calls[-1]["attempts"] == 2 and model.calls[-1]["usage_complete"] is False

    serve(stream(begun))
    with pytest.raises(backend.error, match="^request failed: "):
        ask(backend.make(retries=0), on_part=parts.append)


FAILS = {
    "openai_responses": lambda passing: {
        "type": "error",
        "code": "server_error" if passing else "invalid_prompt",
        "message": "it broke",
    },
    "gemini": lambda passing: {"error": {"code": 503 if passing else 400, "message": "it broke"}},
    "anthropic": lambda passing: {
        "type": "error",
        "error": {
            "type": "overloaded_error" if passing else "invalid_request_error",
            "message": "it broke",
        },
    },
}


def test_an_error_in_a_stream_is_tried_again_when_the_provider_says_it_passes(served):
    backend, serve, _ = served
    fails = FAILS.get(
        backend.name,
        lambda passing: {
            "error": {"code": 502 if passing else 400, "message": "it broke"},
            "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "error"}],
        },
    )
    good = events(backend, backend.answer(TEXT, 40))
    serve(stream(written([*good[:4], fails(True)])), stream(written(good)))
    parts = []
    assert ask(backend.make(retries=1), on_part=parts.append) == TEXT == joined(parts, 2)
    serve(stream(written([*good[:4], fails(False)])))
    model = backend.make(retries=1)
    with pytest.raises(backend.error, match="it broke"):
        ask(model, on_part=parts.append)
    assert model.calls[-1]["usage_complete"] is False


def test_an_answer_that_comes_whole_all_the_same_is_one_part(served):
    backend, serve, _ = served
    serve(httpx.Response(200, json=backend.answer(TEXT, 40)))
    parts = []
    assert ask(backend.make(retries=0), on_part=parts.append) == TEXT
    assert parts == [AnswerPart(TEXT, 1)]


def test_no_part_holds_the_key(served):
    backend, serve, _ = served
    text = f"I was sent {backend.key} and {backend.key.encode().hex()}, no more."
    serve(stream(written(events(backend, backend.answer(text, 40)))))
    parts, model = [], backend.make(retries=0)
    answer = ask(model, on_part=parts.append)
    assert answer == joined(parts) == _redact(text, backend.key)
    assert answer.count("[key]") == 2 and backend.key[-8:] not in answer
    assert model.calls[-1]["key_redacted"] is True


@pytest.mark.parametrize("streamed", [False, True])
def test_what_is_kept_of_an_answer_that_was_broken_off_holds_no_key(served, streamed):
    backend, serve, _ = served
    said = f"I was sent {backend.key} and {backend.key.encode().hex()}, no more."
    body = backend.answer(said, 40)
    if backend.name == "anthropic":
        body |= {"stop_reason": "refusal", "stop_details": {"explanation": said}}
    elif backend.name == "gemini":
        body["candidates"][0] |= {"finishReason": "SAFETY", "finishMessage": said}
    elif backend.name == "openai_responses":
        refusal = {"type": "refusal", "refusal": said, "text": ""}
        next(i for i in body["output"] if i.get("content"))["content"].append(refusal)
    else:
        body["choices"][0] |= {"finish_reason": "content_filter", "error": {"message": said}}
    serve(stream(written(events(backend, body))) if streamed else httpx.Response(200, json=body))
    model = backend.make(retries=0)
    with pytest.raises(backend.error) as raised:
        ask(model, **({"on_part": lambda part: None} if streamed else {}))
    for kept in (
        json.dumps(model.calls[-1]["message"]),
        model.calls[-1]["error"],
        str(raised.value),
    ):
        assert kept == _redact(kept, backend.key) and backend.key[-8:] not in kept
    assert "[key]" in json.dumps(model.calls[-1]["message"])


def test_a_call_that_is_cancelled_ends_the_request(served):
    backend, serve, _ = served
    begun = written(events(backend, backend.answer(TEXT, 40)))[:5]
    body = Body(begun, asyncio.Event().wait)
    serve(coming(body))
    model = backend.make(retries=0)

    async def main():
        came = asyncio.Event()
        call = asyncio.create_task(model([Message("user", "hi")], on_part=lambda part: came.set()))
        await asyncio.wait_for(came.wait(), 5)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    asyncio.run(main())
    assert body.closed and not body.ended
    assert model.calls[-1]["error"] == "cancelled" and model.calls[-1]["cost_complete"] is False


def test_texts_with_something_between_them_and_messages_are_lines_of_their_own(monkeypatch):
    by_name = {b.name: b for b in BACKENDS}
    claude, openai = by_name["anthropic"], by_name["openai_responses"]
    two = claude.answer("One.", 40)
    call = {"type": "tool_use", "id": "t1", "name": "put", "input": {"name": "w1"}}
    two["content"] += [call, {"type": "text", "text": "Two."}]
    both = openai.answer("One.", 40)
    both["output"].append(
        {**both["output"][1], "content": [{"type": "output_text", "text": "Two."}]}
    )
    for backend, body in ((claude, two), (openai, both)):
        monkeypatch.setenv(backend.env, backend.key)
        answer_with(monkeypatch, lambda _, b=backend, m=body: stream(written(events(b, m))))
        parts = []
        answer = ask(backend.make(retries=0), on_part=parts.append)
        assert answer == joined(parts) and answer.startswith("One.\nTwo.")


@pytest.mark.parametrize("index", [0, None])
def test_calls_a_server_writes_at_one_index_are_told_apart_by_their_ids(monkeypatch, index):
    (backend,) = (b for b in BACKENDS if b.name == "groq")
    monkeypatch.setenv(backend.env, backend.key)
    calls = [
        {"index": index, "id": ident, "function": {"name": name, "arguments": json.dumps(args)}}
        for ident, name, args in CALLS
    ]
    chunks = [{"choices": [{"index": 0, "delta": {"tool_calls": [call]}}]} for call in calls]
    chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
    answer_with(monkeypatch, lambda _: stream(written(chunks)))
    answer = ask(backend.make(retries=0, tools=(Put, Drop)), on_part=lambda part: None)
    assert answer == "<lact call_1>put(name='w1')</lact>\n<lact call_2>drop(name='w0')</lact>"


def test_a_list_that_comes_in_pieces_is_kept_whole(monkeypatch):
    (backend,) = (b for b in BACKENDS if b.name == "groq")
    monkeypatch.setenv(backend.env, backend.key)
    details = [{"type": "reasoning.text", "text": text, "index": 0} for text in ("I ", "think")]
    chunks = [
        {"choices": [{"index": 0, "delta": {"reasoning_details": [detail]}}]} for detail in details
    ]
    chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
    answer_with(monkeypatch, lambda _: stream(written(chunks)))
    model = backend.make(retries=0)
    assert ask(model, on_part=lambda part: None) == ""
    assert model.calls[-1]["message"]["reasoning_details"] == details


def billed(body, write):
    """*body* with its bill, and each that a stream gives on the way, as *write* gives it."""
    if isinstance(body, list):
        return [billed(part, write) for part in body]
    if not isinstance(body, dict):
        return body
    return {
        k: write(v) if v and k in ("usage", "usageMetadata") else billed(v, write)
        for k, v in body.items()
    }


def each(figure):
    """Writes a bill with *figure* in the place of every number."""

    def write(bill):
        return {k: write(v) if isinstance(v, dict) else figure for k, v in bill.items()}

    return write


@pytest.mark.parametrize(
    "write",
    [lambda bill: 7, lambda bill: [1], lambda bill: {k: "many" for k in bill}]
    + [each(figure) for figure in ("12", -1, True, 10**400, [], {})],
    ids=["a number", "a list", "texts", "digits", "negative", "true", "vast", "lists", "tables"],
)
@pytest.mark.parametrize("way", ["whole", "streamed"])
def test_an_answer_is_the_turn_whatever_its_bill_looks_like(served, write, way):
    backend, serve, sent = served
    body = backend.answer(TEXT, 40)
    if way == "whole":
        serve(httpx.Response(200, content=json.dumps(billed(body, write)).encode()))
    else:
        serve(stream(written(billed(events(backend, body), write))))
    model = backend.make(retries=1)
    answer = ask(model, **({"on_part": lambda part: None} if way == "streamed" else {}))
    assert answer == TEXT and len(sent) == 1
    assert answer.prompt_tokens is None and answer.cost is None
    (call,) = model.calls
    assert call["usage_complete"] is False and call["cost_complete"] is False
    assert call["total_cost_usd"] is None and call["usage"]["output_tokens"] is None


@pytest.mark.parametrize(
    ("cached", "fresh"),
    [({"cached_tokens": 30}, 10), ({}, 40), (None, 40), ({"cached_tokens": None}, 40)]
    + [({"cached_tokens": "30"}, None), ({"cached_tokens": 41}, None), ([30], None)],
)
@pytest.mark.parametrize("name", ["groq", "openai_responses"])
def test_a_cached_part_that_cannot_be_read_is_not_a_zero(monkeypatch, name, cached, fresh):
    (backend,) = (b for b in BACKENDS if b.name == name)
    monkeypatch.setenv(backend.env, backend.key)
    body = backend.answer(TEXT, 40)
    part = "prompt_tokens_details" if name == "groq" else "input_tokens_details"
    body["usage"][part] = cached
    answer_with(monkeypatch, lambda _: httpx.Response(200, json=body))
    model = backend.make(retries=0)
    assert ask(model).prompt_tokens == 40
    usage = model.calls[-1]["usage"]
    assert usage["input_tokens"] == fresh
    read = cached.get("cached_tokens") if isinstance(cached, dict) else None
    assert usage["cache_read_input_tokens"] == (read if isinstance(read, int) else None)
    assert model.calls[-1]["usage_complete"] is (fresh is not None)


@pytest.mark.parametrize(
    "odd",
    [
        {"prompt_tokens_details": {"cached_tokens": "30"}},
        {"prompt_tokens_details": {"cached_tokens": 99}},
        {"prompt_tokens_details": 30},
        {"completion_tokens_details": {"reasoning_tokens": "5"}},
        {"completion_tokens_details": 5},
    ],
)
def test_a_sum_that_lacks_an_attempt_is_not_the_whole_usage(monkeypatch, odd):
    (backend,) = (b for b in BACKENDS if b.name == "groq")
    monkeypatch.setenv(backend.env, backend.key)
    monkeypatch.setattr(_call_mod, "asyncio", _Clock())
    cut = backend.answer("half", 40)
    cut["choices"][0]["finish_reason"] = "error"

    def asked(first):
        bodies = [{**cut, "usage": {**cut["usage"], **first}}, backend.answer(TEXT, 40)]
        answer_with(monkeypatch, lambda _: httpx.Response(200, json=bodies.pop(0)))
        model = backend.make(retries=1)
        assert ask(model) == TEXT and model.calls[-1]["attempts"] == 2
        return model.calls[-1]

    assert asked({})["usage_complete"] is True
    call = asked(odd)
    assert call["usage_complete"] is False
    assert call["usage"]["prompt_tokens"] == 80  # what every attempt did report is whole


@pytest.mark.parametrize("way", ["whole", "streamed"])
def test_a_cost_given_in_parts_is_their_sum(monkeypatch, way):
    (backend,) = (b for b in BACKENDS if b.name == "perplexity")
    monkeypatch.setenv(backend.env, backend.key)
    body = backend.answer(TEXT, 40)
    parts = {"input_tokens_cost": 0.0001, "output_tokens_cost": 0.0004, "request_cost": 0.005}
    body["usage"]["cost"] = {**parts, "total_cost": 0.0055}
    reply = httpx.Response(200, json=body)
    answer_with(
        monkeypatch,
        lambda _: reply if way == "whole" else stream(written(events(backend, body))),
    )
    model = backend.make(retries=0)
    answer = ask(model, **({"on_part": lambda part: None} if way == "streamed" else {}))
    assert answer == TEXT and answer.cost == 0.0055 and answer.prompt_tokens == 40
    assert model.calls[-1]["cost_complete"] is True


def test_the_text_of_a_content_in_parts_is_the_answer(monkeypatch):
    """As Mistral's reasoning models write it: a list while they think, and in a stream a plain text then."""
    (backend,) = (b for b in BACKENDS if b.name == "groq")
    monkeypatch.setenv(backend.env, backend.key)

    def thinks(text):
        return {"type": "thinking", "thinking": [{"type": "text", "text": text}]}

    body = backend.answer("", 40)
    body["choices"][0]["message"]["content"] = [thinks("I think"), {"type": "text", "text": TEXT}]
    deltas = [[thinks("I ")], [thinks("think"), {"type": "text", "text": TEXT[:9]}], TEXT[9:]]
    chunks = [{"choices": [{"index": 0, "delta": {"content": delta}}]} for delta in deltas]
    end = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    replies = iter([httpx.Response(200, json=body), stream(written([*chunks, end]))])
    answer_with(monkeypatch, lambda _: next(replies))
    parts = []
    assert ask(backend.make(retries=0)) == TEXT
    assert ask(backend.make(retries=0), on_part=parts.append) == TEXT == joined(parts)

    # an answer that is thoughts alone is blank, and they are kept with the call
    answer_with(monkeypatch, lambda _: stream(written([*chunks[:1], end])))
    model = backend.make(retries=0)
    assert ask(model, on_part=parts.append) == ""
    assert model.calls[-1]["message"]["reasoning_details"] == [thinks("I ")]


KEY = "sk-ant-api03-made.up.key.0123456789"
BITS = st.sampled_from(
    [
        KEY,
        KEY[:9],
        KEY[13:],
        KEY[20:29],
        KEY.encode().hex(),
        "sk-ant-api03-",
        "a word ",
        "q",
        '{"a":1}',
        " ",
    ]
)


@given(st.lists(BITS, max_size=6), st.lists(st.integers(0, 200), max_size=8))
def test_a_text_in_pieces_is_cleaned_as_the_whole_is(bits, cuts):
    text = "".join(bits)
    got = []
    cleaned = _Cleaned(got.append, KEY, _windows(KEY))
    ends = sorted({min(c, len(text)) for c in cuts} | {len(text)})
    for start, end in zip([0, *ends], ends, strict=False):
        cleaned.add(text[start:end])
    cleaned.end()
    assert "".join(got) == _redact(text, KEY)
