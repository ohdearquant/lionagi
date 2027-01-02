import asyncio
import base64
import json
import urllib.parse

import httpx
import pytest

from lionagi.backends import Anthropic, AnthropicError, _call, _transport, credentials
from lionagi.backends import anthropic as mod
from lionagi.backends.credentials import Key, Keychain
from lionagi.runtime import Actor, Exhausted, Message, Profile, RunRequest
from tests.wire import CutBody, answer_with


@pytest.fixture(autouse=True)
def _made_up_credentials(monkeypatch):
    """Every test runs under a made-up environment key, which the default credential provider reads
    before the first request; no test reaches a keychain."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-made-up-key-0123456789")


def _named_key(account):
    """A credential provider handing the made-up key under *account*, as a host's pool would."""
    return lambda: Key("sk-ant-made-up-key-0123456789", account=account)


class _NoSleep:
    """asyncio with an instant sleep, so the backoff does not slow the suite."""

    @staticmethod
    async def sleep(_seconds):
        return None

    @staticmethod
    async def to_thread(fn, *args):
        return fn(*args)


def _usage(inp=4, read=0, w5=0, w1h=0, out=3, model="claude-haiku-5-5"):
    return {
        "input_tokens": inp,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": w5 + w1h,
        "cache_creation": {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1h},
        "output_tokens": out,
        "model": model,
    }


def _ok(text, stop="end_turn", usage=None, blocks=None):
    u = dict(usage or _usage())
    model = u.pop("model")
    content = blocks if blocks is not None else [{"type": "text", "text": text}]
    return {"id": "msg_1", "model": model, "content": content, "stop_reason": stop, "usage": u}


def _answers(*replies, headers=None, bodies=None):
    it = iter(replies)

    async def post(payload, timeout, account, heard=None, stream=None, url=None, given=None):
        if bodies is not None:
            bodies.append(json.loads(payload))
        r = next(it)
        if isinstance(r, Exception):
            raise r
        if heard:
            heard(dict(headers or {}))
        return r

    return post


def _marks(body):
    """Where the breakpoints are: 'system' and the index of each marked message."""
    out = []
    for block in body.get("system") or []:
        if "cache_control" in block:
            out.append("system")
    for i, m in enumerate(body["messages"]):
        if any("cache_control" in b for b in m["content"]):
            out.append(i)
    return out


def test_the_head_is_system_with_a_breakpoint_and_the_tail_is_marked(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    bodies = []
    monkeypatch.setattr(mod, "_post", _answers(_ok("fine"), bodies=bodies))
    backend = Anthropic(model="claude-haiku-5-5", stop=["<system turn="])
    view = [
        Message("system", "the head"),
        Message("user", "[j1] go", name="j1"),
        Message("assistant", "<lact a1>run()</lact>", name="t1"),
        Message("system", "<system turn=2>notice</system>", name="n2"),
    ]
    assert asyncio.run(backend(view)) == "fine"
    (body,) = bodies
    assert body["system"] == [
        {"type": "text", "text": "the head", "cache_control": {"type": "ephemeral", "ttl": "5m"}}
    ]
    assert [m["role"] for m in body["messages"]] == [
        "user",
        "assistant",
        "user",
    ]  # a notification as user
    assert _marks(body) == ["system", 2]
    assert body["stop_sequences"] == ["<system turn="] and body["max_tokens"] == 32768
    assert "thinking" not in body and "temperature" not in body and "tools" not in body


def test_the_previous_calls_tail_is_pinned_while_the_view_holds_it_and_never_more_than_three_marks(
    monkeypatch,
):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    bodies = []
    monkeypatch.setattr(mod, "_post", _answers(_ok("a"), _ok("b"), _ok("c"), bodies=bodies))
    backend = Anthropic(model="claude-haiku-5-5", ttl="1h")
    head = Message("system", "the head")
    first = [head, Message("user", "[j1] go", name="j1")]
    asyncio.run(backend(first))
    # the next turn adds many results: the previous tail keeps its mark, the new tail gets one
    second = [*first, Message("assistant", "turn", name="t1")] + [
        Message("user", f"[r{i}] ok", name=f"r{i}") for i in range(25)
    ]
    asyncio.run(backend(second))
    # the fold replaced the previous tail with a summary under its own name: the bytes changed, no pin
    third = [
        head,
        Message("user", "[summary before r25] folded", name="r24", folded=True),
        Message("user", "[j2] on", name="j2"),
    ]
    asyncio.run(backend(third))
    one, two, three = bodies
    assert _marks(one) == ["system", 0]
    assert _marks(two) == ["system", 0, 26] and len(two["messages"]) == 27
    assert _marks(three) == ["system", 1]
    for body in bodies:
        marks = [
            b["cache_control"]
            for m in body["messages"]
            for b in m["content"]
            if "cache_control" in b
        ]
        assert all(m == {"type": "ephemeral", "ttl": "1h"} for m in marks)
        assert len(_marks(body)) <= 3


def test_an_empty_entry_is_sent_as_a_placeholder_block_and_a_view_without_a_message_is_refused(
    monkeypatch,
):
    bodies = []
    monkeypatch.setattr(mod, "_post", _answers(_ok("x"), bodies=bodies))
    backend = Anthropic(model="claude-haiku-5-5")
    asyncio.run(
        backend(
            [
                Message("system", "h"),
                Message("assistant", "  ", name="t1"),
                Message("user", "[j] go", name="j"),
            ]
        )
    )
    assert bodies[0]["messages"][0]["content"] == [{"type": "text", "text": "[empty]"}]
    with pytest.raises(AnthropicError, match="no message after the head"):
        asyncio.run(backend([Message("system", "h")]))
    with pytest.raises(ValueError, match="ttl is one of 5m, 1h"):
        Anthropic(model="m", ttl="2h")


def test_the_count_is_the_answering_attempts_three_input_counts_and_usage_sums_every_attempt(
    monkeypatch,
):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    blank = _ok("", blocks=[], usage=_usage(inp=5, read=900, w5=20, out=1))
    fine = _ok("fine", usage=_usage(inp=4, read=1000, w1h=30, out=7))
    monkeypatch.setattr(mod, "_post", _answers(blank, fine))
    backend = Anthropic(model="claude-haiku-5-5", retries=2)
    reply = asyncio.run(backend([Message("user", "hi", name="j")]))
    assert reply == "fine" and reply.prompt_tokens == 4 + 1000 + 30
    call = backend.calls[-1]
    assert call["attempts"] == 2
    assert call["usage"] == {
        "prompt_tokens": 9 + 1900 + 50,
        "completion_tokens": 8,
        "input_tokens": 9,
        "cache_read_input_tokens": 1900,
        "cache_creation_input_tokens": 50,
        "cache_creation": {"ephemeral_5m_input_tokens": 20, "ephemeral_1h_input_tokens": 30},
        "output_tokens": 8,
        "reasoning_output_tokens": None,
    }
    assert call["finish_reason"] == "stop" and call["native_finish_reason"] == "end_turn"
    assert call["cost_complete"] is True and len(call["attempt_usage"]) == 2


def test_cost_is_the_dated_table_at_the_requests_tier_and_unknown_for_a_model_it_lacks(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    under = _ok("a", usage=_usage(inp=1000, read=50_000, w5=2000, w1h=1000, out=500))
    over = _ok("b", usage=_usage(inp=1000, read=150_000, w5=2000, out=500))
    other = _ok("c", usage=_usage(model="claude-next-9"))
    monkeypatch.setattr(mod, "_post", _answers(under, over, other))
    backend = Anthropic(model="claude-haiku-5-5")
    view = [Message("user", "hi", name="j")]
    replies = [asyncio.run(backend(view)) for _ in range(3)]
    a, b, c = backend.calls
    assert [r.cost for r in replies] == [call["total_cost_usd"] for call in backend.calls]
    assert a["tier"] == "up to 100000"
    assert a["total_cost_usd"] == pytest.approx(
        (1000 * 0.10 + 2000 * 0.125 + 1000 * 0.20 + 50_000 * 0.01 + 500 * 0.50) / 1e6
    )
    assert b["tier"] == "over 100000"
    assert b["total_cost_usd"] == pytest.approx(
        (1000 * 0.50 + 2000 * 0.625 + 150_000 * 0.05 + 500 * 2.50) / 1e6
    )
    assert c["total_cost_usd"] is None and c["cost_complete"] is False and c["tier"] is None
    assert mod.priced("claude-sonnet-5-5") and not mod.priced("claude-next-9")


def test_a_run_ends_once_its_calls_have_cost_its_budget(monkeypatch):
    turn = _ok("still thinking", usage=_usage(inp=1000, out=500))  # 0.00035
    monkeypatch.setattr(mod, "_post", _answers(turn, turn, turn))
    request = RunRequest(inputs=("go",), max_turns=5, cost_budget=0.0005)
    backend = Anthropic(model="claude-haiku-5-5")
    run = asyncio.run(Actor("a").run(Profile("p"), request, backend))
    assert run.outcome == Exhausted(2, "cost") and run.cost == pytest.approx(0.0007)


def test_a_429_waits_its_retry_after_and_a_5xx_backs_off_but_a_401_is_not_retried(monkeypatch):
    waited = []

    class _Sleep(_NoSleep):
        @staticmethod
        async def sleep(seconds):
            waited.append(seconds)

    monkeypatch.setattr(_call, "asyncio", _Sleep)
    busy = AnthropicError("HTTP 429: slow down", status=429, retry_after=7.0)
    down = AnthropicError("HTTP 529: overloaded", status=529)
    monkeypatch.setattr(mod, "_post", _answers(busy, down, _ok("ok")))
    backend = Anthropic(model="claude-haiku-5-5", retries=3)
    assert asyncio.run(backend([Message("user", "hi", name="j")])) == "ok"
    assert waited == [7.0, 4.0] and backend.calls[-1]["attempts"] == 3
    monkeypatch.setattr(
        mod,
        "_post",
        _answers(AnthropicError("HTTP 401: invalid x-api-key", status=401), _ok("never")),
    )
    with pytest.raises(AnthropicError, match="HTTP 401"):
        asyncio.run(Anthropic(model="m", retries=3)([Message("user", "hi", name="j")]))
    assert (
        _transport._wait(0, 10_000.0) == _transport._RETRY_AFTER_MAX
        and _transport._wait(2, None) == 8.0
    )


def test_a_refusal_before_any_billed_attempt_lands_an_envelope_with_a_complete_zero(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    monkeypatch.setattr(
        mod, "_post", _answers(AnthropicError("HTTP 401: invalid x-api-key", status=401))
    )
    backend = Anthropic(model="claude-haiku-5-5", credentials=_named_key("anthropic_api_key_b"))
    with pytest.raises(AnthropicError, match="HTTP 401"):
        asyncio.run(backend([Message("user", "hi", name="j")]))
    (failed,) = backend.calls
    assert failed["error"].startswith("HTTP 401") and failed["attempts"] == 1
    assert failed["total_cost_usd"] == 0.0 and failed["cost_complete"] is True
    assert failed["usage"]["prompt_tokens"] is None and failed["account"] == "anthropic_api_key_b"
    assert failed["usage_complete"] is True  # nothing was sent: the usage is whole, and empty
    # sent and nothing readable came back: billed or not is unknown, so the cost is
    monkeypatch.setattr(mod, "_post", _answers(AnthropicError("request failed: timed out")))
    with pytest.raises(AnthropicError, match="request failed"):
        asyncio.run(
            Anthropic(model="claude-haiku-5-5", retries=0)([Message("user", "hi", name="j")])
        )


def test_a_response_without_usage_has_no_count_and_no_cost(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    bare = {
        "id": "m",
        "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": "x"}],
        "stop_reason": "end_turn",
    }
    monkeypatch.setattr(mod, "_post", _answers(bare))
    backend = Anthropic(model="claude-haiku-5-5")
    reply = asyncio.run(backend([Message("user", "hi", name="j")]))
    assert reply == "x" and reply.prompt_tokens is None
    call = backend.calls[-1]
    assert (
        call["total_cost_usd"] is None and call["cost_complete"] is False and call["tier"] is None
    )
    assert (
        call["usage"]["prompt_tokens"] == call["usage"]["output_tokens"] is None
    )  # no figure, not zero
    assert call["usage_complete"] is False


@pytest.mark.parametrize(
    ("details", "thought", "whole"),
    [
        (None, None, True),
        ({}, None, True),
        ({"thinking_tokens": None}, None, True),
        ({"thinking_tokens": 2}, 2, True),
        ({"thinking_tokens": "2"}, None, False),
        (2, None, False),
    ],
)
def test_a_usage_is_whole_when_every_count_it_names_is_read(monkeypatch, details, thought, whole):
    usage = {**_usage(inp=4, out=3), "output_tokens_details": details}
    monkeypatch.setattr(mod, "_post", _answers(_ok("x", usage=usage)))
    backend = Anthropic(model="claude-haiku-5-5")
    asyncio.run(backend([Message("user", "hi")]))
    (call,) = backend.calls
    assert call["usage"]["reasoning_output_tokens"] == thought
    assert call["usage_complete"] is whole and call["cost_complete"] is True


def test_a_count_the_response_lacks_is_unknown_and_a_bill_with_one_is_incomplete(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    short = _usage(inp=4, out=3)
    del short["output_tokens"]
    monkeypatch.setattr(mod, "_post", _answers(_ok("x", usage=short)))
    backend = Anthropic(model="claude-haiku-5-5")
    reply = asyncio.run(backend([Message("user", "hi", name="j")]))
    assert reply.prompt_tokens == 4  # the three input counts came
    call = backend.calls[-1]
    assert call["usage"]["input_tokens"] == 4 and call["usage"]["output_tokens"] is None
    assert call["total_cost_usd"] is None and call["cost_complete"] is False
    assert call["usage_complete"] is False
    # a count that is not a count is unknown too, and a zero is a zero
    odd = _usage(inp=4, out=0)
    odd["cache_read_input_tokens"] = "7"
    monkeypatch.setattr(mod, "_post", _answers(_ok("x", usage=odd)))
    reply = asyncio.run(backend([Message("user", "hi", name="j")]))
    assert reply.prompt_tokens is None and backend.calls[-1]["usage"]["output_tokens"] == 0
    assert backend.calls[-1]["cost_complete"] is False


def test_a_write_the_response_does_not_split_is_priced_at_the_requests_ttl(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    unsplit = _usage(inp=0, w5=1000)
    del unsplit["cache_creation"]
    for ttl, price in (("1h", 0.20), ("5m", 0.125)):
        monkeypatch.setattr(mod, "_post", _answers(_ok("x", usage=unsplit)))
        backend = Anthropic(model="claude-haiku-5-5", ttl=ttl)
        asyncio.run(backend([Message("user", "hi", name="j")]))
        call = backend.calls[-1]
        assert call["total_cost_usd"] == pytest.approx((1000 * price + 3 * 0.50) / 1e6)
        assert call["cost_complete"] and call["usage"]["cache_creation_input_tokens"] == 1000
        split = {"ephemeral_5m_input_tokens": None, "ephemeral_1h_input_tokens": None}
        assert call["usage"]["cache_creation"] == split
    # a split that does not sum to the write it splits, or half a split, certifies nothing: the bill
    # stays open under either TTL
    k5, k1h = "ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"
    splits = [
        {k5: 0, k1h: 0},
        {k5: 300, k1h: 300},
        {k5: 700, k1h: 700},
        {k1h: 1200},
        {k1h: 1000},
        {k5: 0},
    ]
    # a split the response carries but that is not a count is read as a split, never as none: the
    # bill stays open, not priced at the request's TTL
    splits += [{k5: -1, k1h: -1}, {k5: "1000", k1h: "0"}, {k5: True, k1h: 999}, {}, None]
    for ttl in ("1h", "5m"):
        for split in splits:
            odd = _usage(inp=0, w5=0, w1h=0)
            odd["cache_creation_input_tokens"] = 1000
            odd["cache_creation"] = split
            monkeypatch.setattr(mod, "_post", _answers(_ok("x", usage=odd)))
            backend = Anthropic(model="claude-haiku-5-5", ttl=ttl)
            asyncio.run(backend([Message("user", "hi", name="j")]))
            call = backend.calls[-1]
            assert call["total_cost_usd"] is None and call["cost_complete"] is False, (ttl, split)
            assert call["usage"]["cache_creation_input_tokens"] == 1000
    # the split, when it comes, is the price whatever the request asked
    monkeypatch.setattr(mod, "_post", _answers(_ok("x", usage=_usage(inp=0, w1h=1000))))
    backend = Anthropic(model="claude-haiku-5-5", ttl="5m")
    asyncio.run(backend([Message("user", "hi", name="j")]))
    assert backend.calls[-1]["total_cost_usd"] == pytest.approx((1000 * 0.20 + 3 * 0.50) / 1e6)
    # a request that asked for no cache has a price while nothing was written, and none for a write
    # nobody gave a life
    for written, cost in ((0, (4 * 0.10 + 3 * 0.50) / 1e6), (1000, None)):
        usage = {**unsplit, "input_tokens": 4, "cache_creation_input_tokens": written}
        monkeypatch.setattr(mod, "_post", _answers(_ok("x", usage=usage)))
        backend = Anthropic(model="claude-haiku-5-5", ttl=None)
        asyncio.run(backend([Message("user", "hi", name="j")]))
        call = backend.calls[-1]
        assert call["total_cost_usd"] == (cost if cost is None else pytest.approx(cost))
        assert call["cost_complete"] is (cost is not None)


def test_a_view_refused_before_any_request_lands_an_envelope_with_zero_attempts(monkeypatch):
    sent = []
    monkeypatch.setattr(mod, "_post", _answers(_ok("x"), bodies=sent))
    backend = Anthropic(model="claude-haiku-5-5", credentials=_named_key("anthropic_api_key_c"))
    with pytest.raises(AnthropicError, match="no message after the head"):
        asyncio.run(backend([Message("system", "h")]))
    (failed,) = backend.calls
    assert failed["attempts"] == 0 and sent == []
    assert failed["error"].startswith("the view has no message")
    # the view is read before the provider is asked, so a refused view reads no key and names no account
    assert "account" not in failed


@pytest.mark.parametrize("refused", ["a body that cannot be encoded", "a malformed view"])
def test_a_body_that_cannot_be_built_or_encoded_is_refused_before_any_request_with_none_counted(
    monkeypatch, refused
):
    # the body was encoded inside the request, which counted it as sent, and only this backend's own
    # error landed an envelope, so a view it could not read raised with none
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-made-up-key-0123456789")
    sent = []
    answer_with(monkeypatch, lambda req: sent.append(req))
    if refused == "a body that cannot be encoded":
        backend, view = (
            Anthropic(model="claude-haiku-5-5", temperature=object()),
            [Message("user", "hi")],
        )
        said = "the request could not be built: TypeError"
    else:
        backend, view = Anthropic(model="claude-haiku-5-5"), [object()]
        said = "the request could not be built: AttributeError"
    with pytest.raises(AnthropicError) as e:
        asyncio.run(backend(view))
    assert str(e.value) == said and e.value.__context__ is None and sent == []
    (failed,) = backend.calls
    assert failed["attempts"] == 0 and failed["error"] == said
    assert failed["total_cost_usd"] == 0.0 and failed["cost_complete"] is True
    assert (
        failed["total_cost_usd"] == 0.0
        and failed["cost_complete"] is True
        and failed["limits"] == {}
    )


def test_a_call_that_fails_after_a_billed_attempt_keeps_the_bill_with_its_account(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    blank = _ok("", blocks=[], usage=_usage(inp=4, out=2))
    refusal = AnthropicError(
        "HTTP 400: bad", status=400, headers={"request-id": "req_400", "date": "x"}
    )
    monkeypatch.setattr(mod, "_post", _answers(blank, refusal))
    backend = Anthropic(
        model="claude-haiku-5-5", retries=2, credentials=_named_key("anthropic_api_key_a")
    )
    with pytest.raises(AnthropicError, match="HTTP 400"):
        asyncio.run(backend([Message("user", "hi", name="j")]))
    (failed,) = backend.calls
    assert failed["error"] == "HTTP 400: bad" and failed["attempts"] == 2
    assert failed["limits"] == {"request-id": "req_400"}  # the refusing response's, kept
    assert failed["usage"]["output_tokens"] == 2 and failed["account"] == "anthropic_api_key_a"
    # the refused second attempt billed nothing: the one billed attempt is the whole, known bill
    assert failed["total_cost_usd"] == pytest.approx((4 * 0.10 + 2 * 0.50) / 1e6)
    assert failed["cost_complete"] is True and failed["attempt_usage"][0]["output_tokens"] == 2
    # an unreadable last response leaves its own headers on the envelope, not an earlier attempt's
    cut = AnthropicError(
        "request failed: unreadable response body: <html>", headers={"request-id": "req_cut"}
    )
    monkeypatch.setattr(mod, "_post", _answers(blank, cut))
    backend = Anthropic(model="claude-haiku-5-5", retries=1)
    with pytest.raises(AnthropicError, match="unreadable"):
        asyncio.run(backend([Message("user", "hi", name="j")]))
    (failed,) = backend.calls
    assert failed["limits"] == {"request-id": "req_cut"} and failed["cost_complete"] is False


def test_a_tool_use_block_alone_is_the_turn_as_text_and_beside_text_follows_it(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    use = {"type": "tool_use", "id": "tu_1", "name": "run", "input": {"cmd": "ls"}}
    alone = _ok("", stop="tool_use", blocks=[use])
    mixed = _ok("", stop="tool_use", blocks=[{"type": "text", "text": "<lvar v1>kept</lvar>"}, use])
    monkeypatch.setattr(mod, "_post", _answers(alone, mixed))
    backend = Anthropic(model="claude-haiku-5-5", retries=3)
    text = asyncio.run(backend([Message("user", "hi", name="j")]))
    assert text.startswith("<lact auto_") and text.endswith(">run(cmd='ls')</lact>")
    assert backend.calls[-1]["attempts"] == 1
    (kept,) = backend.calls[-1]["tool_calls"]
    assert kept["id"] == "tu_1" and kept["function"] == {"name": "run", "arguments": {"cmd": "ls"}}
    assert backend.calls[-1]["finish_reason"] == "tool_calls"
    both = asyncio.run(backend([Message("user", "hi", name="j")]))
    assert both == f"<lvar v1>kept</lvar>\n{text}"


def test_a_tool_use_block_beside_whitespace_only_text_is_still_the_turn_as_text(monkeypatch):
    # a blank text block is no turn: read as text, it handed back "\n" and dropped the call
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    use = {"type": "tool_use", "id": "tu_1", "name": "run", "input": {"cmd": "ls"}}
    blank = _ok("", stop="tool_use", blocks=[{"type": "text", "text": "\n"}, use])
    monkeypatch.setattr(mod, "_post", _answers(blank))
    backend = Anthropic(model="claude-haiku-5-5", retries=3)
    text = asyncio.run(backend([Message("user", "hi", name="j")]))
    assert text.startswith("<lact auto_") and text.endswith(">run(cmd='ls')</lact>")


def test_a_turn_cut_at_the_output_cap_reads_length_and_thinking_blocks_are_not_kept(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    cut = _ok(
        "",
        stop="max_tokens",
        blocks=[{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "<lact a1>run("}],
        usage={**_usage(out=40), "output_tokens_details": {"thinking_tokens": 30}},
    )
    bodies = []
    monkeypatch.setattr(mod, "_post", _answers(cut, bodies=bodies))
    backend = Anthropic(model="claude-haiku-5-5", effort="high", retries=2)
    assert asyncio.run(backend([Message("user", "hi", name="j")])) == "<lact a1>run("
    call = backend.calls[-1]
    assert call["finish_reason"] == "length" and call["attempts"] == 1
    assert call["usage"]["reasoning_output_tokens"] == 30
    # the current models take adaptive thinking under an effort; a token budget is refused
    assert bodies[0]["thinking"] == {"type": "adaptive"} and bodies[0]["output_config"] == {
        "effort": "high"
    }
    plain = Anthropic(model="claude-haiku-5-5").body([Message("user", "hi", name="j")])
    assert "thinking" not in plain and "output_config" not in plain
    # a capped turn that wrote only thinking is handed back blank; its content is kept, less the thinking
    only = _ok(
        "",
        stop="max_tokens",
        blocks=[{"type": "thinking", "thinking": "private"}, {"type": "text", "text": ""}],
    )
    monkeypatch.setattr(mod, "_post", _answers(only))
    backend = Anthropic(model="claude-haiku-5-5", effort="high", retries=0)
    assert asyncio.run(backend([Message("user", "hi", name="j")])) == ""
    assert backend.calls[-1]["message"] == [{"type": "text", "text": ""}]
    assert "private" not in json.dumps(backend.calls)


def test_a_blank_answer_is_sampled_again_then_handed_over_blank_with_its_content_kept(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    nothing = _ok("", blocks=[])
    monkeypatch.setattr(mod, "_post", _answers(nothing, nothing, _ok("never")))
    backend = Anthropic(model="claude-haiku-5-5", retries=1)
    assert asyncio.run(backend([Message("user", "hi", name="j")])) == ""
    assert backend.calls[-1]["attempts"] == 2 and backend.calls[-1]["message"] == []


@pytest.mark.parametrize("text", [None, "The first ha"])
@pytest.mark.parametrize(
    ("details", "told"),
    [
        (
            {"category": "cyber", "explanation": "It could harm."},
            "the model declined: It could harm.",
        ),
        ({"category": "cyber", "explanation": None}, "the model declined: cyber"),
        ({"category": None, "explanation": None}, "the model declined"),
        (None, "the model declined"),
    ],
)
def test_an_answer_the_model_declined_is_an_error_that_says_why_and_is_asked_once(
    monkeypatch, text, details, told
):
    blocks = [] if text is None else [{"type": "text", "text": text}]
    declined = _ok("", stop="refusal", blocks=blocks, usage=_usage(out=7))
    declined["stop_details"] = details and {"type": "refusal", **details}
    monkeypatch.setattr(mod, "_post", _answers(declined))
    backend = Anthropic(model="claude-haiku-5-5", retries=4)
    with pytest.raises(AnthropicError) as raised:
        asyncio.run(backend([Message("user", "hi", name="j")]))
    assert str(raised.value) == told and raised.value.declined is True
    (call,) = backend.calls
    assert call["attempts"] == 1 and call["usage"]["output_tokens"] == 7
    assert call["cost_complete"] is True and call.get("message", []) == blocks


def _paused(*blocks, **given):
    return {**_ok("", stop="pause_turn", blocks=list(blocks), usage=_usage(out=100)), **given}


LOOKS = {"type": "text", "text": "I look."}


def test_a_turn_the_provider_paused_is_carried_on(monkeypatch):
    thinks = {"type": "thinking", "thinking": "private", "signature": "s"}
    search = {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "q"}}
    found = {"type": "web_search_tool_result", "tool_use_id": "s1", "content": []}
    first = _paused(thinks, LOOKS, search, container={"id": "c1", "expires_at": "later"})
    second = _paused(found, {"type": "text", "text": "The sky"})
    bodies, last = [], _ok(" is blue.", usage=_usage(out=100))
    monkeypatch.setattr(mod, "_post", _answers(first, second, last, bodies=bodies))
    tools = [{"type": "web_search_20260209", "name": "web_search"}]
    backend = Anthropic(model="claude-haiku-5-5", retries=0, extra={"tools": tools})
    answer = asyncio.run(backend([Message("user", "hi", name="j")]))
    assert answer == "I look.\nThe sky is blue." and answer.prompt_tokens is None
    asked = bodies[0]
    paused = [{"role": "assistant", "content": answer["content"]} for answer in (first, second)]
    messages = asked.pop("messages")
    assert bodies[1:] == [
        {**asked, "messages": [*messages, *paused[:n]], "container": "c1"} for n in (1, 2)
    ]
    (call,) = backend.calls
    assert call["attempts"] == 1 and call["usage"]["output_tokens"] == 300
    assert len(call["attempt_usage"]) == 3 and call["cost_complete"] is True
    assert "private" not in json.dumps(backend.calls)


def test_what_a_tool_of_the_provider_brought_raises_no_estimate(monkeypatch):
    found = {"type": "web_search_tool_result", "tool_use_id": "s1", "content": []}
    view = [Message("user", "word " * 6_000, name="j")]
    for blocks, scaled in ([LOOKS], True), ([found, LOOKS], False):
        answer = _ok("", blocks=blocks, usage=_usage(inp=40_000))
        monkeypatch.setattr(mod, "_post", _answers(answer))
        backend = Anthropic(model="claude-haiku-5-5", max_input_tokens=100_000)
        asyncio.run(backend(view))
        assert (backend._input_scale > 1) is scaled


def test_a_turn_that_fails_as_it_is_carried_on_is_begun_again_and_all_of_it_is_billed(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    bodies, busy = [], AnthropicError("HTTP 529: overloaded", status=529)
    monkeypatch.setattr(mod, "_post", _answers(_paused(LOOKS), busy, _ok("Blue."), bodies=bodies))
    backend = Anthropic(model="claude-haiku-5-5", retries=1)
    assert asyncio.run(backend([Message("user", "hi", name="j")])) == "Blue."
    assert bodies[2] == bodies[0] and len(bodies[1]["messages"]) == 2
    assert backend.calls[-1]["attempts"] == 2
    assert backend.calls[-1]["usage"]["output_tokens"] == 103


def test_a_turn_that_is_paused_without_end_is_an_error(monkeypatch):
    bodies = []
    monkeypatch.setattr(mod, "_post", _answers(*[_paused(LOOKS)] * 9, bodies=bodies))
    backend = Anthropic(model="claude-haiku-5-5")
    with pytest.raises(AnthropicError, match="paused the answer 5 times") as raised:
        asyncio.run(backend([Message("user", "hi", name="j")]))
    assert raised.value.declined is False and len(bodies) == 5
    assert backend.calls[-1]["usage"]["output_tokens"] == 500


def test_an_answer_that_fits_its_schema_not_is_sampled_again(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    wrong = _ok('{"a": ', stop="schema_enforcement_failed")
    monkeypatch.setattr(mod, "_post", _answers(wrong, _ok('{"a": 1}'), wrong))
    ask = [Message("user", "hi", name="j")]
    assert asyncio.run(Anthropic(model="claude-haiku-5-5", retries=1)(ask)) == '{"a": 1}'
    with pytest.raises(AnthropicError, match="finish_reason=schema_enforcement_failed"):
        asyncio.run(Anthropic(model="claude-haiku-5-5", retries=0)(ask))


@pytest.mark.parametrize("stop", ["model_context_window_exceeded", "server_timeout"])
def test_an_answer_cut_at_another_limit_than_that_of_tokens_is_cut(monkeypatch, stop):
    cut = _ok("The first ha", stop=stop)
    monkeypatch.setattr(mod, "_post", _answers(cut))
    backend = Anthropic(model="claude-haiku-5-5")
    reply = asyncio.run(backend([Message("user", "hi", name="j")]))
    assert reply == "The first ha" and reply.limited is True
    assert backend.calls[-1]["native_finish_reason"] == stop


def test_a_body_cut_mid_read_keeps_its_own_headers_on_the_failed_envelope(monkeypatch):
    headers = {"request-id": "req_cut", "anthropic-ratelimit-requests-remaining": "7"}
    answer_with(monkeypatch, lambda req: httpx.Response(200, headers=headers, stream=CutBody()))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "made-up-key-01")
    with pytest.raises(AnthropicError, match="RemoteProtocolError"):
        asyncio.run(mod._post(b'{"model": "m"}', 1.0, "made-up-key-01"))
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    backend = Anthropic(model="claude-haiku-5-5", retries=0)
    with pytest.raises(AnthropicError, match="RemoteProtocolError"):
        asyncio.run(backend([Message("user", "hi", name="j")]))
    (failed,) = backend.calls
    assert failed["limits"] == {
        "request-id": "req_cut",
        "anthropic-ratelimit-requests-remaining": "7",
    }
    assert failed["cost_complete"] is False and failed["attempts"] == 1


def test_a_refusal_whose_body_is_cut_mid_read_is_still_that_refusal_with_its_headers(monkeypatch):
    def cut(code, request_id):
        headers = {"request-id": request_id, "Retry-After": "0"}
        return httpx.Response(code, headers=headers, stream=CutBody())

    monkeypatch.setenv("ANTHROPIC_API_KEY", "made-up-key-01")
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    # first attempt: the refusal keeps its status, so a 401 is not retried and its headers ride
    answer_with(monkeypatch, lambda req: cut(401, "req_401"))
    backend = Anthropic(model="claude-haiku-5-5", retries=2)
    with pytest.raises(
        AnthropicError, match="HTTP 401: \\(the body could not be read: RemoteProtocolError\\)"
    ):
        asyncio.run(backend([Message("user", "hi", name="j")]))
    (failed,) = backend.calls
    assert failed["limits"] == {"request-id": "req_401"} and failed["attempts"] == 1
    assert failed["total_cost_usd"] == 0.0 and failed["cost_complete"] is True
    # after a billed blank answer: the 503's cut body ends the call with the bill kept and the 503 named
    _respond(monkeypatch, _body(json.dumps(_ok("", blocks=[]))), cut(503, "req_503"))
    backend = Anthropic(model="claude-haiku-5-5", retries=1)
    with pytest.raises(AnthropicError, match="HTTP 503"):
        asyncio.run(backend([Message("user", "hi", name="j")]))
    (failed,) = backend.calls
    assert failed["limits"] == {"request-id": "req_503"} and failed["attempts"] == 2
    assert failed["usage"]["prompt_tokens"] == 4 and failed["cost_complete"] is True
    assert len(failed["attempt_usage"]) == 1  # a refusal is not a billed attempt


def _raise(e):
    raise e


def test_the_limits_and_request_id_ride_the_envelope(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    headers = {
        "anthropic-ratelimit-input-tokens-remaining": "1999",
        "anthropic-ratelimit-requests-limit": "1000",
        "request-id": "req_1",
        "content-type": "application/json",
    }
    monkeypatch.setattr(mod, "_post", _answers(_ok("x"), headers=headers))
    backend = Anthropic(model="claude-haiku-5-5")
    asyncio.run(backend([Message("user", "hi", name="j")]))
    assert backend.calls[-1]["limits"] == {
        "anthropic-ratelimit-input-tokens-remaining": "1999",
        "anthropic-ratelimit-requests-limit": "1000",
        "request-id": "req_1",
    }


def test_the_key_comes_from_the_credential_provider_asked_once_per_call(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    asked = []

    def provider():
        asked.append(1)
        return Key(f"sk-ant-made-up-key-{len(asked):010d}", account="pool-a")

    sent = []

    async def post(payload, timeout, key, heard=None, stream=None, url=None, given=None):
        sent.append(key)
        if len(sent) == 1:
            raise AnthropicError("HTTP 500: overloaded", status=500)
        return _ok("x")

    monkeypatch.setattr(mod, "_post", post)
    backend = Anthropic(model="claude-haiku-5-5", credentials=provider)
    asyncio.run(backend([Message("user", "hi", name="j")]))
    # the retry within the call goes out on the key the call was handed; the next call asks again
    assert len(asked) == 1 and sent == ["sk-ant-made-up-key-0000000001"] * 2
    asyncio.run(backend([Message("user", "hi", name="j")]))
    assert len(asked) == 2 and sent[-1] == "sk-ant-made-up-key-0000000002"
    assert [c["account"] for c in backend.calls] == ["pool-a", "pool-a"]

    async def later():
        return "sk-ant-made-up.from-a-coroutine"

    backend = Anthropic(model="claude-haiku-5-5", credentials=later)
    asyncio.run(backend([Message("user", "hi", name="j")]))
    assert sent[-1] == "sk-ant-made-up.from-a-coroutine" and "account" not in backend.calls[-1]
    # with no provider given, the environment variable is read, at each call
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(AnthropicError, match="^ANTHROPIC_API_KEY: not in the environment$"):
        asyncio.run(Anthropic(model="claude-haiku-5-5")([Message("user", "hi", name="j")]))


def test_the_key_rides_only_the_request_header_and_is_in_no_envelope_or_error(monkeypatch):
    seen = {}

    def urlopen(req):
        seen["headers"], seen["body"] = req.headers, req.content.decode()
        return _body(json.dumps(_ok("hi")))

    answer_with(monkeypatch, urlopen)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-made-up-key-0123456789")
    backend = Anthropic(model="claude-haiku-5-5")
    asyncio.run(backend([Message("system", "h"), Message("user", "[j] go", name="j")]))
    assert seen["headers"]["x-api-key"] == "sk-ant-made-up-key-0123456789"
    assert "sk-ant-made-up" not in seen["body"]
    assert "sk-ant-made-up" not in json.dumps(backend.calls) and "sk-ant-made-up" not in repr(
        backend
    )

    answer_with(monkeypatch, lambda req: httpx.Response(401, headers={"retry-after": "3"}))
    with pytest.raises(AnthropicError, match="HTTP 401") as e:
        asyncio.run(mod._post(b'{"model": "m"}', 5.0, "sk-ant-made-up-key-0123456789"))
    assert e.value.status == 401 and e.value.retry_after == 3.0
    assert "sk-ant-made-up" not in str(e.value)


def _respond(monkeypatch, *responses):
    """The answers to the requests, in order: a response, or an exception to raise."""
    it = iter(responses)

    def urlopen(req):
        nxt = next(it)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    answer_with(monkeypatch, urlopen)


def _http_error(code, body, headers=None):
    return httpx.Response(code, headers=headers, content=body)


def _body(raw, headers=None):
    return httpx.Response(200, headers=headers or {"request-id": "r"}, content=raw)


def _windows(key):
    return [key[i : i + 8] for i in range(len(key) - 7)]


def test_a_provider_body_echoing_the_key_is_redacted_from_the_error_and_the_envelope(monkeypatch):
    key = "sk-ant-made.up-key-0123456789abcdef"
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    echo = json.dumps({"error": {"message": f"bad key {key}; and a part of it: {key[10:30]}"}})
    _respond(monkeypatch, _http_error(400, echo, {"request-id": "req_echo"}))
    backend = Anthropic(model="claude-haiku-5-5", retries=0)
    with pytest.raises(AnthropicError, match="HTTP 400") as e:
        asyncio.run(backend([Message("user", "hi", name="j")]))
    written = str(e.value) + json.dumps(backend.calls)
    assert "[key]" in str(e.value) and backend.calls[-1]["limits"] == {"request-id": "req_echo"}
    assert not any(w in written for w in _windows(key))
    # a 200 whose body is unreadable and echoes it: the same
    _respond(monkeypatch, _body(f"<html>{key}</html>"))
    backend = Anthropic(model="claude-haiku-5-5", retries=0)
    with pytest.raises(AnthropicError, match="unreadable") as e:
        asyncio.run(backend([Message("user", "hi", name="j")]))
    assert not any(w in str(e.value) + json.dumps(backend.calls) for w in _windows(key))
    assert (
        _transport._redact("abcdefghij", "abcdefghij") == "[key]"
        and _transport._redact("x", "short") == "x"
    )


def test_a_key_in_a_header_name_is_redacted_before_the_name_is_lowered_and_in_any_case(monkeypatch):
    key = "sk-ant-Made.UP-key-0123456789ABCDEF"
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setattr(_call, "asyncio", _NoSleep)

    named = {
        "Request-Id": "req_named",
        f"Anthropic-RateLimit-{key}": "7",  # as sent
        f"anthropic-ratelimit-folded-{key.lower()}": "8",  # case-folded by a hop
        f"anthropic-ratelimit-part-{key[9:21].upper()}": "9",  # eight in a row, folded the other way
        # every byte escaped, which no escaper that keeps unreserved characters writes
        "anthropic-ratelimit-escaped-" + "".join(f"%{b:02X}" for b in key.encode()): "10",
    }

    _respond(monkeypatch, _body(json.dumps(_ok("done")), named))
    backend = Anthropic(model="claude-haiku-5-5", retries=0)
    asyncio.run(backend([Message("user", "hi", name="j")]))
    limits = backend.calls[-1]["limits"]
    assert limits["request-id"] == "req_named" and len(limits) == 5, limits
    written = json.dumps(backend.calls).lower()
    assert not any(w.lower() in written for w in _windows(key)), limits
    assert key[9:17].lower() not in urllib.parse.unquote(written), limits
    assert "anthropic-ratelimit-[key]" in limits and "anthropic-ratelimit-folded-[key]" in limits
    assert "anthropic-ratelimit-escaped-[key]" in limits, limits


def test_an_account_outside_the_label_form_is_refused_before_any_request_and_recorded_nowhere(
    monkeypatch,
):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    answer_with(monkeypatch, lambda req: _raise(AssertionError("sent")))
    with pytest.raises(credentials.CredentialError, match="never holding 'sk-ant'") as e:
        Key("sk-ant-made-up-key-0123456789", account="my-SK-ANT-account")
    assert "my-SK-ANT" not in str(e.value)
    # one handed over past the Key's own check is refused by the backend the same way
    bent = Key("sk-ant-made-up-key-0123456789", account="a")
    for account in ("sk-ant-api03-0123456789", 7):
        object.__setattr__(bent, "account", account)
        backend = Anthropic(model="claude-haiku-5-5", credentials=lambda: bent)
        with pytest.raises(AnthropicError, match="never holding") as e:
            asyncio.run(backend([Message("user", "hi", name="j")]))
        (failed,) = backend.calls
        assert failed["attempts"] == 0 and "account" not in failed
        assert "api03" not in json.dumps(backend.calls) and "api03" not in str(e.value)


def test_a_key_that_is_not_one_line_of_printable_ascii_is_refused_before_any_request(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    answer_with(monkeypatch, lambda req: _raise(AssertionError("sent")))
    for bad in ("sk-ant-two\nlines", "sk-ant-with space", "sk-ant-ключ", " sk-ant-padded"):
        monkeypatch.setenv("ANTHROPIC_API_KEY", bad)
        backend = Anthropic(model="claude-haiku-5-5")
        backend._tail = "before"
        with pytest.raises(AnthropicError, match="printable ASCII") as e:
            asyncio.run(backend([Message("user", "hi", name="j")]))
        (failed,) = backend.calls
        assert failed["attempts"] == 0 and failed["error"].startswith(
            "ANTHROPIC_API_KEY in the environment"
        )
        assert backend._tail == "before"
        assert bad[:8] not in str(e.value) and bad[:8] not in json.dumps(failed), bad
    # a keychain item of two lines is refused the same way, naming the account and not the value
    tool = tmp_path / "security"
    tool.write_text('#!/bin/sh\nprintf "sk-ant-item-0123456789\\nsecond-line\\n"\n')
    tool.chmod(0o755)
    monkeypatch.setattr(credentials, "SECURITY", str(tool))
    backend = Anthropic(
        model="claude-haiku-5-5", credentials=Keychain("ANTHROPIC_API_KEY", "anthropic_api_key_a")
    )
    with pytest.raises(
        AnthropicError, match="item of account 'anthropic_api_key_a' is not one line"
    ) as e:
        asyncio.run(backend([Message("user", "hi", name="j")]))
    assert "sk-ant-item" not in str(e.value) and "second" not in str(e.value)
    assert "sk-ant-item" not in json.dumps(backend.calls) and backend.calls[-1]["attempts"] == 0


def test_a_refusal_before_dispatch_keeps_the_tail_and_a_cancellation_while_posting_moves_it(
    monkeypatch,
):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    monkeypatch.setattr(mod, "_post", _answers(_ok("a")))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-made-up-key-0123456789")
    backend = Anthropic(model="claude-haiku-5-5")
    asyncio.run(backend([Message("user", "[j1] go", name="j1")]))
    assert backend._tail == "j1"
    longer = [Message("user", "[j1] go", name="j1"), Message("user", "[j2] on", name="j2")]
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(AnthropicError, match="not in the environment"):
        asyncio.run(backend(longer))
    assert backend._tail == "j1" and backend.calls[-1]["attempts"] == 0  # nothing went out
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-made-up-key-0123456789")

    async def cancelled(body, timeout, key, heard=None, stream=None, url=None, given=None):
        raise asyncio.CancelledError()

    monkeypatch.setattr(mod, "_post", cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(backend(longer))
    cut = backend.calls[-1]
    assert backend._tail == "j2"  # the request was out: the provider may hold the prefix
    assert cut["error"] == "cancelled" and cut["attempts"] == 1 and cut["attempt_usage"] == [{}]
    # the tail is only where the cache is read from: the next call sends the cancelled call's part too
    told = json.dumps(backend.body([*longer, Message("user", "[j3] last", name="j3")])["messages"])
    assert all(part in told for part in ("[j1] go", "[j2] on", "[j3] last"))


def test_retry_after_as_an_http_date_is_read_against_now_and_every_wait_is_within_the_bound():
    import datetime
    import email.utils

    now = datetime.datetime.now(datetime.UTC)
    ahead = email.utils.format_datetime(now + datetime.timedelta(seconds=35), usegmt=True)
    behind = email.utils.format_datetime(now - datetime.timedelta(seconds=60), usegmt=True)
    assert 33.0 <= _transport._retry_after({"retry-after": ahead}) <= 35.0
    assert _transport._retry_after({"retry-after": behind}) == 0.0
    assert (
        _transport._retry_after({"retry-after": "soon"}) is None
        and _transport._retry_after({}) is None
    )
    assert _transport._wait(0, _transport._retry_after({"retry-after": ahead})) <= 35.0
    assert (
        _transport._wait(30, None) == _transport._RETRY_AFTER_MAX
        and _transport._wait(5, None) == 64.0
    )


def test_a_transport_error_echoing_the_key_is_redacted_like_a_body(monkeypatch):
    key = "sk-ant-made.up-key-0123456789abcdef"
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    for raised in (
        httpx.ConnectError(f"resolver says {key}"),
        httpx.ReadError(f"reset after {key}"),
    ):
        _respond(monkeypatch, raised)
        backend = Anthropic(model="claude-haiku-5-5", retries=0)
        with pytest.raises(AnthropicError, match="request failed") as e:
            asyncio.run(backend([Message("user", "hi", name="j")]))
        written = str(e.value) + json.dumps(backend.calls)
        assert "[key]" in str(e.value) and not any(w in written for w in _windows(key)), raised


def test_a_keychain_value_is_read_as_stored_and_refused_outside_the_header_form_naming_no_byte(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    answer_with(monkeypatch, lambda req: _raise(AssertionError("sent")))
    tool = tmp_path / "security"
    monkeypatch.setattr(credentials, "SECURITY", str(tool))
    provider = Keychain("ANTHROPIC_API_KEY", "anthropic_api_key_a")
    cases = {
        "padded": b'printf " sk-ant-item-0123456789\\n"',
        "carriage": b'printf "sk-ant-item-0123456789\\r\\n"',
        "bytes": b'printf "sk-ant-item-\\377\\376-0123456789\\n"',
        "long": b'printf "%0.s" ; head -c 1025 /dev/zero | tr "\\0" "k"; printf "\\n"',
    }
    for label, line in cases.items():
        tool.write_bytes(b"#!/bin/sh\n" + line + b"\n")
        tool.chmod(0o755)
        backend = Anthropic(model="claude-haiku-5-5", credentials=provider)
        with pytest.raises(
            AnthropicError, match="item of account 'anthropic_api_key_a' is not one line"
        ) as e:
            asyncio.run(backend([Message("user", "hi", name="j")]))
        written = str(e.value) + json.dumps(backend.calls)
        assert "0123456789" not in written and "\\x" not in written and "position" not in written, (
            label
        )
    tool.write_bytes(b'#!/bin/sh\nprintf "sk-ant-item-0123456789\\n"\n')
    assert asyncio.run(provider()).value == "sk-ant-item-0123456789"  # a corrected item, read again
    assert _transport._KEY.fullmatch("k" * 1024) and not _transport._KEY.fullmatch("k" * 1025)


def test_a_cancellation_in_a_backoff_counts_the_request_sent_and_bills_nothing(monkeypatch):
    class _Backoff(_NoSleep):
        @staticmethod
        async def sleep(_seconds):
            raise asyncio.CancelledError()

    monkeypatch.setattr(_call, "asyncio", _Backoff)
    busy = AnthropicError("HTTP 429: busy", status=429, headers={"request-id": "r429"})
    monkeypatch.setattr(mod, "_post", _answers(busy, _ok("never")))
    backend = Anthropic(model="claude-haiku-5-5")
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(backend([Message("user", "hi", name="j")]))
    (cut,) = backend.calls
    assert backend._tail == "j" and cut["attempts"] == 1 and cut["attempt_usage"] == []
    assert cut["limits"] == {"request-id": "r429"}


def test_a_200_in_another_shape_is_a_failed_attempt_on_the_envelope_not_an_exception(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    shapes = (
        {"content": "x", "usage": {}, "stop_reason": "end_turn"},
        {"content": [{"type": "text", "text": "x"}, 3], "usage": {}, "stop_reason": "end_turn"},
        {"content": [{"type": "text", "text": "x"}], "usage": {}, "stop_reason": ["end_turn"]},
    )
    for shape in shapes:
        _respond(monkeypatch, _body(json.dumps(shape)))
        backend = Anthropic(model="claude-haiku-5-5", retries=0)
        with pytest.raises(AnthropicError, match="unreadable response body"):
            asyncio.run(backend([Message("user", "hi", name="j")]))
        (failed,) = backend.calls
        assert (
            failed["attempts"] == 1
            and failed["attempt_usage"] == [{}]
            and not failed["cost_complete"]
        )
        assert failed["limits"] == {"request-id": "r"}
    # a count table whose parts are not tables reads as unknown, never as an error
    odd = {**_usage(), "cache_creation": [5], "output_tokens_details": "many"}
    monkeypatch.setattr(mod, "_post", _answers(_ok("x", usage=odd)))
    backend = Anthropic(model="claude-haiku-5-5")
    asyncio.run(backend([Message("user", "hi", name="j")]))
    assert (
        backend.calls[-1]["total_cost_usd"] is None
        and backend.calls[-1]["usage"]["reasoning_output_tokens"] is None
    )


def test_a_retry_after_that_is_not_a_finite_number_is_read_as_absent():
    for v in ("nan", "inf", "-inf", "NaN"):
        assert _transport._retry_after({"retry-after": v}) is None, v
    assert (
        _transport._retry_after({"retry-after": "7.5"}) == 7.5 and _transport._wait(0, None) == 2.0
    )


def test_an_echo_of_the_key_in_an_encoding_a_reader_decodes_is_redacted_from_the_error(monkeypatch):
    import base64
    import urllib.parse

    key = "sk-ant-made.up-key-0123456789abcdef+/=?&"
    monkeypatch.setenv("ANTHROPIC_API_KEY", key.replace("+/=?&", "zzzzz"))
    key = key.replace("+/=?&", "zzzzz")
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    header = f"x-api-key: {key}".encode()
    echoes = {
        "percent": urllib.parse.quote(key, safe=""),
        "every byte percent-escaped": "".join(f"%{b:02X}" for b in key.encode()),
        "every byte percent-escaped, lower": "".join(f"%{b:02x}" for b in key.encode()),
        "hex": key.encode().hex(),
        "HEX": key.encode().hex().upper(),
        "base64 at each alignment": " ".join(
            base64.b64encode(p + key.encode()).decode() for p in (b"", b"a", b"ab")
        ),
        "url-safe base64 of the header line": base64.urlsafe_b64encode(header).decode(),
    }
    # the key's own characters in each form, sixteen in a row: what must not survive, whatever surrounds it
    raw = key.encode()
    cores = [base64.b64encode(raw[i:][: len(raw[i:]) // 3 * 3]).decode() for i in range(3)]
    secret = [
        key,
        raw.hex(),
        raw.hex().upper(),
        "".join(f"%{b:02X}" for b in raw),
        "".join(f"%{b:02x}" for b in raw),
        *cores,
        *(c.replace("+", "-").replace("/", "_") for c in cores),
    ]
    for label, echo in echoes.items():
        _respond(
            monkeypatch, _http_error(400, json.dumps({"error": {"message": f"you sent {echo}"}}))
        )
        backend = Anthropic(model="claude-haiku-5-5", retries=0)
        with pytest.raises(AnthropicError, match="HTTP 400") as e:
            asyncio.run(backend([Message("user", "hi", name="j")]))
        written = str(e.value) + json.dumps(backend.calls)
        assert "[key]" in str(e.value), label
        for form in secret:
            for i in range(len(form) - 15):
                assert form[i : i + 16] not in written, (label, form[i : i + 16])
    # the redaction leaves text that holds none of it alone, a short key included
    assert _transport._redact("prompt is too long: 210000 tokens > 200000 maximum", key) == (
        "prompt is too long: 210000 tokens > 200000 maximum"
    )
    assert (
        _transport._redact("x", "short") == "x"
        and _transport._redact("abcdefghij", "abcdefghij") == "[key]"
    )


def test_every_field_a_success_carries_is_scrubbed_of_the_key_and_the_envelope_says_so(monkeypatch):
    key = "sk-ant-made.up-key-0123456789abcdef"
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setattr(_call, "asyncio", _NoSleep)

    headers = {"request-id": "req_1", "anthropic-ratelimit-tokens-remaining": f"9 {key}"}
    body = {
        "id": "msg_1",
        "model": "claude-haiku-5-5",
        "stop_reason": "tool_use",
        "content": [
            {"type": "tool_use", "id": "t", "name": "run", "input": {key: f"echo {key[3:30]}"}}
        ],
        "usage": _usage() | {"model": None},
        "extension": {"note": f"saw {key}"},
    }
    del body["usage"]["model"]
    _respond(monkeypatch, _body(json.dumps(body), headers))
    backend = Anthropic(model="claude-haiku-5-5", retries=0)
    reply = asyncio.run(backend([Message("user", "hi", name="j")]))
    written = str(reply) + json.dumps(backend.calls)
    assert not any(w in written for w in _windows(key)), written
    (envelope,) = backend.calls
    assert envelope["key_redacted"] is True and envelope["limits"]["request-id"] == "req_1"
    assert (
        "[key]" in envelope["extension"]["note"]
        and "[key]" in envelope["limits"]["anthropic-ratelimit-tokens-remaining"]
    )
    # a clean answer carries no such mark
    _respond(monkeypatch, _body(json.dumps(_ok("fine"))))
    asyncio.run(backend([Message("user", "hi", name="j")]))
    assert "key_redacted" not in backend.calls[-1]


def test_an_answer_naming_the_keys_public_start_is_not_rewritten_and_one_past_it_is(monkeypatch):
    # every window of the key was matched, its first eight characters too, so an answer about the key
    # form came back as `[key]` with the envelope marked
    key = "sk-ant-api03-" + "AbCd0123" * 10
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    said = "Keys look like sk-ant-api03-...; the start alone is sk-ant-a"
    _respond(monkeypatch, _body(json.dumps(_ok(said))))
    backend = Anthropic(model="claude-haiku-5-5", retries=0)
    assert asyncio.run(backend([Message("user", "hi", name="j")])) == said
    assert "key_redacted" not in backend.calls[-1]
    _respond(
        monkeypatch, _body(json.dumps(_ok(f"it was {key[6:24]}")))
    )  # from its sixth: '-api03-A' ...
    assert asyncio.run(backend([Message("user", "hi", name="j")])) == "it was [key]"
    assert backend.calls[-1]["key_redacted"] is True


@pytest.mark.parametrize(
    "public, echo",
    [
        (
            "sk-or-v1-",
            "k-or-v1-",
        ),  # the secret part opens with eight characters the start also holds
        ("sk-ant-api03-", "-ant-api"),  # eight straddling the boundary that the start also holds
    ],
)
def test_a_run_past_the_public_start_that_spells_the_starts_own_characters_is_still_redacted(
    public, echo
):
    # the start's windows were taken off by their text, so a window of the secret spelling the same
    # characters came back as written
    key = public + ("k-or-v1-" if echo == "k-or-v1-" else "ant-api0") + "Qz8Wm2Lp" * 6
    assert echo in public and echo in key[len(public) - 1 :]
    assert _transport._redact(f"it opens {echo} and ends", key) == "it opens [key] and ends"
    # a key whose secret holds no such run still leaves the start's own characters alone
    assert (
        _transport._redact(f"it opens {echo} and ends", public + "Qz8Wm2Lp" * 7)
        == f"it opens {echo} and ends"
    )


@pytest.mark.parametrize("echo", ["key", "suffix"])
def test_an_echo_across_the_500th_character_is_redacted_before_the_cut_and_the_error_keeps_no_context(
    monkeypatch, echo
):
    key = "sk-ant-api03-" + "AbCd0123" * 10
    body = "x" * 493 + (key if echo == "key" else key[20:])
    _respond(monkeypatch, _http_error(401, body))
    with pytest.raises(AnthropicError) as e:
        asyncio.run(mod._post(b"{}", 5.0, key))
    assert str(e.value) == "HTTP 401: " + "x" * 493 + "[key]"
    assert e.value.__context__ is None  # the replaced exception held the body unredacted
    _respond(monkeypatch, httpx.ReadError(f"reset after {key}"))
    with pytest.raises(AnthropicError) as e:
        asyncio.run(mod._post(b"{}", 5.0, key))
    assert str(e.value) == "request failed: ReadError: reset after [key]"
    assert e.value.__context__ is None


def test_a_200_without_content_or_with_unreadable_values_is_a_failed_attempt_and_a_huge_count_is_unknown(
    monkeypatch,
):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    bodies = (
        json.dumps({"usage": {}, "stop_reason": "end_turn"}),
        json.dumps({"content": None, "usage": {}, "stop_reason": "end_turn"}),
        json.dumps(
            {"content": [{"type": "text", "text": 7}], "usage": {}, "stop_reason": "end_turn"}
        ),
        json.dumps({"content": [{"type": "text"}], "usage": {}, "stop_reason": "end_turn"}),
        '{"content": [], "usage": {"input_tokens": ' + "9" * 5000 + "}}",
        "[" * 100_000 + "]" * 100_000,
    )
    for raw in bodies:
        _respond(monkeypatch, _body(raw))
        backend = Anthropic(model="claude-haiku-5-5", retries=0)
        with pytest.raises(AnthropicError, match="unreadable response body"):
            asyncio.run(backend([Message("user", "hi", name="j")]))
        (failed,) = backend.calls
        assert (
            failed["attempts"] == 1
            and failed["attempt_usage"] == [{}]
            and not failed["cost_complete"]
        ), raw[:60]
    huge = _usage() | {"input_tokens": 10**400}
    monkeypatch.setattr(mod, "_post", _answers(_ok("x", usage=huge)))
    backend = Anthropic(model="claude-haiku-5-5")
    asyncio.run(backend([Message("user", "hi", name="j")]))
    (envelope,) = backend.calls
    assert envelope["usage"]["input_tokens"] is None and envelope["total_cost_usd"] is None
    assert not envelope["usage_complete"] and not envelope["cost_complete"]


def test_any_other_error_past_the_preflight_lands_a_failed_envelope_naming_only_its_class(
    monkeypatch,
):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    odd = {
        "id": "m",
        "model": "claude-haiku-5-5",
        "content": [],
        "stop_reason": ["end_turn"],
        "usage": {},
    }
    monkeypatch.setattr(mod, "_post", _answers(odd))
    backend = Anthropic(model="claude-haiku-5-5")
    with pytest.raises(AnthropicError, match=r"^the response could not be read: TypeError$") as e:
        asyncio.run(backend([Message("user", "hi", name="j")]))
    assert (
        e.value.__context__ is None
    )  # raised inside the handler, it kept the TypeError it replaced
    (failed,) = backend.calls
    assert (
        failed["attempts"] == 1 and failed["error"] == "the response could not be read: TypeError"
    )
    assert backend._tail == "j"


def test_a_key_under_eight_characters_is_refused_and_eight_in_a_row_are_redacted_in_base64_at_any_offset(
    monkeypatch,
):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    sent = []
    answer_with(monkeypatch, lambda req: sent.append(req))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "e" * 7)
    backend = Anthropic(model="claude-haiku-5-5")
    with pytest.raises(AnthropicError, match="8 to 1024 characters") as e:
        asyncio.run(backend([Message("user", "hi", name="j")]))
    assert "eeeeeee" not in str(e.value) and sent == [] and backend.calls[-1]["attempts"] == 0
    # any eight of the key's characters in a row, base64-encoded at each of the three byte offsets a longer
    # text can put them at, standard and URL-safe, are redacted; so is a short key whole
    for key in ("sk-ant-made-up-key-0123456789", "k3y-n1ne!"):
        for start in range(len(key) - 7):
            piece = key[start : start + 8].encode()
            for offset in range(3):
                for encode in (base64.b64encode, base64.urlsafe_b64encode):
                    echo = encode(b"P" * offset + piece + b"Q" * 3).decode()
                    assert "[key]" in _transport._redact(echo, key), (key, start, offset)


def test_a_usage_reporting_a_zero_prompt_anchors_nothing_and_bills_as_unknown(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    monkeypatch.setattr(mod, "_post", _answers(_ok("fine", usage=_usage(inp=0, out=0))))
    backend = Anthropic(model="claude-haiku-5-5")
    reply = asyncio.run(backend([Message("user", "hi", name="j")]))
    assert reply == "fine" and reply.prompt_tokens is None  # a non-positive count anchors nothing
    call = backend.calls[-1]
    assert call["usage"]["prompt_tokens"] is None and call["usage_complete"] is False
    assert call["total_cost_usd"] is None and call["cost_complete"] is False


def test_a_cancellation_while_the_body_is_coming_keeps_the_headers_already_read(monkeypatch):
    coming = asyncio.Event()

    class _Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            coming.set()
            await asyncio.Event().wait()
            yield b""

    headers = {"request-id": "req_slow", "anthropic-ratelimit-requests-remaining": "7"}
    answer_with(monkeypatch, lambda request: httpx.Response(200, headers=headers, stream=_Slow()))
    backend = Anthropic(model="claude-haiku-5-5", retries=0)

    async def go():
        task = asyncio.create_task(backend([Message("user", "hi", name="j")]))
        await coming.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    (failed,) = backend.calls
    assert failed["error"] == "cancelled" and failed["attempts"] == 1
    assert failed["limits"] == {
        "request-id": "req_slow",
        "anthropic-ratelimit-requests-remaining": "7",
    }
