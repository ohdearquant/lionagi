# SPDX-License-Identifier: Apache-2.0
"""An account block whose ledger write is refused (ADR-0126 Amendment 17).

Each test runs the real endpoint over a stub transport, as in ``test_routed_endpoint``, and
refuses one ledger write the way the ledger does when it is busy or unavailable: the block a
401 writes, the reason it records, or the transaction a billing rejection settles in.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

import lionhub.providers.anthropic.accounts._ledger as ledger_module
import lionhub.providers.anthropic.accounts._router as router_module
from lionagi.service.accounts._types import (
    AccountRoutingError,
    RejectionZero,
    RouterErrorCode,
    Scope,
    UnknownOutcome,
)
from lionagi.service.resilience import RetryConfig
from tests.service.accounts.test_routed_endpoint import (
    CANARY,
    REQUEST,
    StubResponse,
    _attempts,
    _block_reason,
    _http_statuses,
    _install_accounts,
    _model,
    _prime,
    _response,
    _send,
    _warm_rows,
)
from tests.service.accounts.test_routed_rejection_class import _Rejection, _typed

STREAMED = pytest.mark.parametrize("streamed", [False, True], ids=["call", "stream"])
REFUSALS = pytest.mark.parametrize(
    "code",
    [RouterErrorCode.LEDGER_BUSY, RouterErrorCode.LEDGER_UNAVAILABLE],
    ids=["busy", "unavailable"],
)
BILLING_MESSAGES = {
    "credit_balance_low": "Your credit balance is too low to access the Anthropic API.",
    "spend_limit_reached": "You have reached your specified workspace API usage limits.",
}
BILLING = pytest.mark.parametrize("billing_class", list(BILLING_MESSAGES))


@pytest.fixture(autouse=True)
def _reset_router_after_test():
    yield
    router_module._reset_router_test_dependencies()


def _refuse_next(monkeypatch, name, code, *, when=lambda *args: True):
    """Refuse the next call of ``CredentialLedger.<name>`` that ``when`` accepts, once."""
    original = getattr(ledger_module.CredentialLedger, name)
    refused = []

    async def refusing(self, *args, **kwargs):
        if not refused and when(*args):
            refused.append(args)
            raise AccountRoutingError(code)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(ledger_module.CredentialLedger, name, refusing)
    return refused


def _unauthorized():
    return StubResponse(401, {"error": CANARY})


def _billing(billing_class):
    return _Rejection(400, _typed(BILLING_MESSAGES[billing_class]))


def _block_generation(path, account):
    with sqlite3.connect(path) as connection:
        return connection.execute(
            "SELECT block_generation FROM account WHERE provider = 'anthropic' AND name = ?",
            (account,),
        ).fetchone()[0]


def _routed_model(monkeypatch, responses):
    model, transport = _model(monkeypatch, responses)
    model.endpoint.config.max_retries = 0
    return model, transport


async def _call(model, owner, streamed=False):
    """One request in ``owner``'s routing scope, so later requests reuse its binding."""
    scope = Scope("branch", owner, "anthropic")
    if streamed:
        async for _ in model.endpoint.stream(REQUEST, _routing_scope=scope):
            pass
    else:
        await model.endpoint.call(REQUEST, _routing_scope=scope)


async def _refused_by_provider(model, transport, owner):
    """Send one request that the provider refuses; the call fails either way."""
    sent = len(transport.calls)
    with suppress(AccountRoutingError):
        await _call(model, owner)
    assert len(transport.calls) == sent + 1


def _refusal_warnings(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and "ledger refused" in record.getMessage()
    ]


@pytest.mark.asyncio
@STREAMED
@pytest.mark.parametrize(
    ("refused_write", "code"),
    [
        (None, None),
        ("block", RouterErrorCode.LEDGER_BUSY),
        ("block", RouterErrorCode.LEDGER_UNAVAILABLE),
        ("reason", RouterErrorCode.LEDGER_BUSY),
        ("reason", RouterErrorCode.LEDGER_UNAVAILABLE),
    ],
    ids=["both-written", "block-busy", "block-unavailable", "reason-busy", "reason-unavailable"],
)
async def test_a_refused_write_on_a_401_leaves_the_other_and_the_caller_gets_auth_failed(
    monkeypatch, tmp_path, caplog, streamed, refused_write, code
):
    path, model, transport, warm = await _prime(monkeypatch, tmp_path, [_unauthorized()])
    model.endpoint.retry_config = RetryConfig(max_retries=2, base_delay=0.01, jitter=False)
    ((account, _),) = warm
    refused = []
    if refused_write == "block":
        refused = _refuse_next(monkeypatch, "block", code)
    elif refused_write == "reason":
        refused = _refuse_next(
            monkeypatch,
            "settle",
            code,
            when=lambda _id, evidence: isinstance(evidence, UnknownOutcome),
        )

    with caplog.at_level(logging.WARNING), pytest.raises(AccountRoutingError) as caught:
        await _send(model, streamed)

    assert len(refused) == (refused_write is not None)
    attempt_id, attempt_account, state, cost, outcome = _attempts(path)[-1]
    assert type(caught.value) is AccountRoutingError
    assert caught.value.code is RouterErrorCode.AUTH_FAILED
    assert (caught.value.account, caught.value.attempt_id, caught.value.http_status) == (
        account,
        UUID(attempt_id),
        401,
    )
    assert len(transport.calls) == 2
    assert attempt_account == account
    assert (state, cost) == ("open", None)
    pending = router_module.get_router()._pending_blocks
    if refused_write == "reason":
        assert outcome is None and _http_statuses(path)[-1] == (None,)
    else:
        assert outcome == "auth_required" and _http_statuses(path)[-1] == (401,)
        assert _warm_rows(path) == []
    if refused_write == "block":
        assert _block_reason(path, account) is None
        assert set(pending) == {account}
    else:
        assert _block_reason(path, account) == "auth_required"
        assert pending == {}
    warnings = _refusal_warnings(caplog)
    if refused_write is None:
        assert warnings == []
    else:
        assert any(code.value in message and attempt_id in message for message in warnings)
    assert CANARY not in caplog.text


@pytest.mark.asyncio
@STREAMED
@BILLING
@pytest.mark.parametrize(
    "code",
    [None, RouterErrorCode.LEDGER_BUSY, RouterErrorCode.LEDGER_UNAVAILABLE],
    ids=["control-written", "busy", "unavailable"],
)
async def test_a_refused_billing_block_is_held_and_the_caller_gets_the_rejection(
    monkeypatch, tmp_path, caplog, streamed, billing_class, code
):
    path = _install_accounts(monkeypatch, tmp_path)
    model, transport = _routed_model(monkeypatch, [_billing(billing_class), _response()])
    owner = uuid4()
    refused = []
    if code is not None:
        refused = _refuse_next(monkeypatch, "settle_billing_rejection", code)

    with caplog.at_level(logging.WARNING), pytest.raises(AccountRoutingError) as caught:
        await _call(model, owner, streamed)

    assert len(refused) == (code is not None)
    error = caught.value
    assert error.code is RouterErrorCode.REQUEST_REJECTED
    assert error.rejection_class == billing_class
    attempt_id, account, state, _cost, _outcome = _attempts(path)[-1]
    assert len(transport.calls) == 1
    pending = router_module.get_router()._pending_blocks
    warnings = _refusal_warnings(caplog)
    if code is None:
        assert error.billing_block == billing_class
        assert _block_reason(path, account) == billing_class
        assert state == "settled"
        assert pending == {}
        assert warnings == []
    else:
        assert error.billing_block is None
        assert "billing_block=" not in str(error)
        assert _block_reason(path, account) is None
        assert state == "open"
        assert set(pending) == {account}
        assert pending[account][0] == billing_class
        assert any(code.value in message and attempt_id in message for message in warnings)

    # The scope's next request finds its account blocked for the billing class either way.
    with pytest.raises(AccountRoutingError) as blocked:
        await _call(model, owner, streamed)
    assert blocked.value.code is RouterErrorCode.ACCOUNT_BLOCKED
    assert blocked.value.billing_block == billing_class
    assert len(transport.calls) == 1
    assert _block_reason(path, account) == billing_class
    assert router_module.get_router()._pending_blocks == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [True, False], ids=["held", "control-dropped"])
async def test_a_probe_reservation_writes_a_held_billing_block_first(monkeypatch, tmp_path, held):
    """A probe needs a billing block on its account; the held one is written before it."""
    path = _install_accounts(monkeypatch, tmp_path)
    model, transport = _routed_model(monkeypatch, [_billing("spend_limit_reached")])
    _refuse_next(monkeypatch, "settle_billing_rejection", RouterErrorCode.LEDGER_BUSY)
    await _refused_by_provider(model, transport, uuid4())
    router = router_module.get_router()
    assert set(router._pending_blocks) == {"primary"}
    if not held:
        router._pending_blocks.clear()

    if held:
        attempt = await router.begin_probe("primary")
        assert attempt.account == "primary"
        assert _block_reason(path, "primary") == "spend_limit_reached"
        assert router._pending_blocks == {}
    else:
        with pytest.raises(AccountRoutingError):
            await router.begin_probe("primary")
        assert _block_reason(path, "primary") is None


@pytest.mark.asyncio
@REFUSALS
async def test_a_refused_settlement_of_a_rejection_that_does_not_block_still_raises(
    monkeypatch, tmp_path, code
):
    """Only a block is held: a refused write with nothing to block reaches the caller."""
    path = _install_accounts(monkeypatch, tmp_path)
    model, _ = _routed_model(
        monkeypatch, [_Rejection(400, _typed("prompt is too long: 300000 tokens"))]
    )
    refused = _refuse_next(monkeypatch, "settle", code)

    with pytest.raises(AccountRoutingError) as caught:
        await _call(model, uuid4())

    assert len(refused) == 1
    assert caught.value.code is code
    assert router_module.get_router()._pending_blocks == {}
    assert _block_reason(path, "primary") is None


@pytest.mark.asyncio
@REFUSALS
@pytest.mark.parametrize(
    ("rejection_class", "held"),
    [("credit_balance_low", True), ("prompt_too_long", False)],
    ids=["control-billing-class", "not-a-billing-class"],
)
async def test_the_router_holds_only_a_rejection_the_ledger_would_have_blocked(
    monkeypatch, tmp_path, code, rejection_class, held
):
    """A caller that marks a rejection as billing does not decide the block: the class does,
    as in the ledger, so a refused write is held only where the ledger would have blocked."""
    _install_accounts(monkeypatch, tmp_path)
    router = router_module.get_router()
    refused = _refuse_next(monkeypatch, "settle_billing_rejection", code)
    attempt = SimpleNamespace(attempt_id=uuid4(), account="primary")
    evidence = RejectionZero(400, "invalid_request_error", rejection_class, "request_rejected")

    if held:
        reason = await router.settle_rejection(
            attempt, evidence, http_status=400, billing_rejection=True
        )
        assert reason is None
        assert router._pending_blocks["primary"][0] == rejection_class
    else:
        with pytest.raises(AccountRoutingError) as caught:
            await router.settle_rejection(
                attempt, evidence, http_status=400, billing_rejection=True
            )
        assert caught.value.code is code
        assert router._pending_blocks == {}
    assert len(refused) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [True, False], ids=["held", "control-dropped"])
async def test_the_next_reservation_writes_a_held_block_before_it_reserves(
    monkeypatch, tmp_path, held
):
    path = _install_accounts(monkeypatch, tmp_path)
    model, transport = _routed_model(monkeypatch, [_unauthorized(), _response()])
    owner = uuid4()
    _refuse_next(monkeypatch, "block", RouterErrorCode.LEDGER_BUSY)
    await _refused_by_provider(model, transport, owner)
    router = router_module.get_router()
    assert set(router._pending_blocks) == {"primary"}
    if not held:
        router._pending_blocks.clear()

    if held:
        with pytest.raises(AccountRoutingError) as caught:
            await _call(model, owner)
        assert caught.value.code is RouterErrorCode.ACCOUNT_BLOCKED
        assert len(transport.calls) == 1
        assert _block_reason(path, "primary") == "auth_required"
        assert router._pending_blocks == {}
    else:
        await _call(model, owner)
        assert len(transport.calls) == 2
        assert _block_reason(path, "primary") is None
        assert _attempts(path)[-1][1] == "primary"


@pytest.mark.asyncio
@REFUSALS
async def test_a_ledger_that_still_refuses_fails_every_reservation_and_keeps_the_entry(
    monkeypatch, tmp_path, code
):
    path = _install_accounts(monkeypatch, tmp_path)
    model, transport = _routed_model(monkeypatch, [_unauthorized(), _response()])
    _refuse_next(monkeypatch, "block", RouterErrorCode.LEDGER_BUSY)
    await _refused_by_provider(model, transport, uuid4())
    refused = _refuse_next(monkeypatch, "block_unless_cleared_since", code)

    with pytest.raises(AccountRoutingError) as caught:
        await _call(model, uuid4())

    assert len(refused) == 1
    assert caught.value.code is code
    assert len(transport.calls) == 1
    assert len(_attempts(path)) == 1
    assert set(router_module.get_router()._pending_blocks) == {"primary"}
    assert _block_reason(path, "primary") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cleared", ["after", "before"], ids=["cleared-after", "control-cleared-before"]
)
async def test_an_operator_clear_after_the_refusal_wins_over_the_held_block(
    monkeypatch, tmp_path, cleared
):
    path = _install_accounts(monkeypatch, tmp_path)
    model, transport = _routed_model(monkeypatch, [_unauthorized(), _response()])
    owner = uuid4()
    router = router_module.get_router()
    _refuse_next(monkeypatch, "block", RouterErrorCode.LEDGER_BUSY)
    await _refused_by_provider(model, transport, owner)
    await router.ledger.clear_block(uuid4(), "anthropic", "primary", "operator clear")
    if cleared == "before":
        # Date the held block after the clear, so the clear is the earlier of the two.
        ((reason, _since),) = router._pending_blocks.values()
        router._pending_blocks["primary"] = (
            reason,
            router.ledger.read_clock() + timedelta(seconds=1),
        )

    if cleared == "after":
        await _call(model, owner)
        assert len(transport.calls) == 2
        assert _block_reason(path, "primary") is None
    else:
        with pytest.raises(AccountRoutingError) as caught:
            await _call(model, owner)
        assert caught.value.code is RouterErrorCode.ACCOUNT_BLOCKED
        assert len(transport.calls) == 1
        assert _block_reason(path, "primary") == "auth_required"
    assert router._pending_blocks == {}


@pytest.mark.asyncio
async def test_a_held_block_leaves_an_existing_block_and_its_generation_alone(
    monkeypatch, tmp_path
):
    path = _install_accounts(monkeypatch, tmp_path)
    model, transport = _routed_model(monkeypatch, [_unauthorized()])
    owner = uuid4()
    router = router_module.get_router()
    _refuse_next(monkeypatch, "block", RouterErrorCode.LEDGER_BUSY)
    await _refused_by_provider(model, transport, owner)
    await router.ledger.block("anthropic", "primary", "manual")
    generation = _block_generation(path, "primary")

    with pytest.raises(AccountRoutingError) as caught:
        await _call(model, owner)

    assert caught.value.code is RouterErrorCode.ACCOUNT_BLOCKED
    assert len(transport.calls) == 1
    assert _block_reason(path, "primary") == "manual"
    assert _block_generation(path, "primary") == generation
    assert router._pending_blocks == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("replaced", [True, False], ids=["replaced", "control-unchanged"])
async def test_an_entry_replaced_while_its_write_runs_is_kept(monkeypatch, tmp_path, replaced):
    path = _install_accounts(monkeypatch, tmp_path)
    model, transport = _routed_model(monkeypatch, [_unauthorized()])
    router = router_module.get_router()
    _refuse_next(monkeypatch, "block", RouterErrorCode.LEDGER_BUSY)
    await _refused_by_provider(model, transport, uuid4())
    ((reason, since),) = router._pending_blocks.values()
    newer = (reason, since + timedelta(seconds=1))
    original = ledger_module.CredentialLedger.block_unless_cleared_since

    async def replacing(self, *args, **kwargs):
        if replaced:
            # A later refusal on the same account replaces the entry while this write runs.
            router._pending_blocks["primary"] = newer
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(ledger_module.CredentialLedger, "block_unless_cleared_since", replacing)

    await router._write_pending_blocks()

    assert _block_reason(path, "primary") == "auth_required"
    assert router._pending_blocks == ({"primary": newer} if replaced else {})


@pytest.mark.asyncio
async def test_concurrent_reservations_write_one_held_block_once(monkeypatch, tmp_path):
    path = _install_accounts(monkeypatch, tmp_path)
    model, transport = _routed_model(monkeypatch, [_unauthorized()])
    owner = uuid4()
    _refuse_next(monkeypatch, "block", RouterErrorCode.LEDGER_BUSY)
    await _refused_by_provider(model, transport, owner)
    generation = _block_generation(path, "primary")

    results = await asyncio.gather(_call(model, owner), _call(model, owner), return_exceptions=True)

    assert [type(result) for result in results] == [AccountRoutingError, AccountRoutingError]
    assert {result.code for result in results} == {RouterErrorCode.ACCOUNT_BLOCKED}
    assert len(transport.calls) == 1
    assert _block_reason(path, "primary") == "auth_required"
    assert _block_generation(path, "primary") == generation + 1
    assert router_module.get_router()._pending_blocks == {}


async def _record_refusal_read_at(monkeypatch, router, since):
    """A 401 on ``primary`` whose clock read ``since`` and whose two writes are both refused."""
    attempt = SimpleNamespace(account="primary", attempt_id=uuid4())
    _refuse_next(monkeypatch, "block", RouterErrorCode.LEDGER_BUSY)
    _refuse_next(
        monkeypatch,
        "settle",
        RouterErrorCode.LEDGER_BUSY,
        when=lambda attempt_id, _evidence: attempt_id == attempt.attempt_id,
    )
    router.ledger.read_clock = lambda: since
    try:
        await router.record_auth_refusal(attempt, "auth_required", http_status=401)
    finally:
        del router.ledger.read_clock


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["earlier-completes-last", "control-in-order"])
async def test_an_earlier_refusal_completing_last_keeps_the_later_entry(
    monkeypatch, tmp_path, order
):
    path = _install_accounts(monkeypatch, tmp_path)
    model, transport = _routed_model(monkeypatch, [_response(), _unauthorized(), _response()])
    owner = uuid4()
    # A first request puts the account in the ledger, so an operator can clear it.
    await _call(model, owner)
    router = router_module.get_router()
    earlier = router.ledger.read_clock()
    # An operator clear after the earlier refusal's reading and before the later one's.
    await router.ledger.clear_block(uuid4(), "anthropic", "primary", "operator clear")
    if order == "control-in-order":
        await _record_refusal_read_at(monkeypatch, router, earlier)
    _refuse_next(monkeypatch, "block", RouterErrorCode.LEDGER_BUSY)
    await _refused_by_provider(model, transport, owner)
    ((_reason, later),) = router._pending_blocks.values()
    assert later > earlier
    if order == "earlier-completes-last":
        await _record_refusal_read_at(monkeypatch, router, earlier)

    assert router._pending_blocks == {"primary": ("auth_required", later)}
    with pytest.raises(AccountRoutingError) as caught:
        await _call(model, owner)

    assert caught.value.code is RouterErrorCode.ACCOUNT_BLOCKED
    assert len(transport.calls) == 2
    assert _block_reason(path, "primary") == "auth_required"
    assert router._pending_blocks == {}


def _clock_fails_after_the_answer(monkeypatch, transport, *, reads=None):
    """Make the ledger's clock return a naive time once the provider has answered.

    The attempt is reserved while the clock still works. With ``reads`` set, only that many
    reads after the answer fail and the clock then works again; otherwise every later read
    fails.
    """
    sent = len(transport.calls)
    working = ledger_module.now_utc
    failed = []

    def clock():
        if len(transport.calls) > sent and (reads is None or len(failed) < reads):
            failed.append(1)
            return datetime.now(UTC).replace(tzinfo=None)
        return working()

    monkeypatch.setattr(ledger_module, "now_utc", clock)


CLOCK = pytest.mark.parametrize(
    "clock_fails", [True, False], ids=["clock-fails", "control-clock-works"]
)


@pytest.mark.asyncio
@STREAMED
@CLOCK
async def test_a_clock_that_fails_after_a_401_does_not_stop_the_block(
    monkeypatch, tmp_path, streamed, clock_fails
):
    path, model, transport, warm = await _prime(monkeypatch, tmp_path, [_unauthorized()])
    model.endpoint.retry_config = RetryConfig(max_retries=2, base_delay=0.01, jitter=False)
    ((account, _),) = warm
    if clock_fails:
        _clock_fails_after_the_answer(monkeypatch, transport)

    with pytest.raises(AccountRoutingError) as caught:
        await _send(model, streamed)

    _attempt_id, attempt_account, state, _cost, outcome = _attempts(path)[-1]
    assert attempt_account == account
    assert len(transport.calls) == 2
    assert caught.value.code is RouterErrorCode.AUTH_FAILED
    assert (state, outcome) == ("open", "auth_required")
    assert _block_reason(path, account) == "auth_required"
    assert router_module.get_router()._pending_blocks == {}


@pytest.mark.asyncio
@STREAMED
@REFUSALS
@CLOCK
async def test_a_refused_block_with_a_failing_clock_holds_nothing(
    monkeypatch, tmp_path, caplog, streamed, code, clock_fails
):
    path, model, transport, warm = await _prime(monkeypatch, tmp_path, [_unauthorized()])
    model.endpoint.retry_config = RetryConfig(max_retries=2, base_delay=0.01, jitter=False)
    ((account, _),) = warm
    refused = _refuse_next(monkeypatch, "block", code)
    if clock_fails:
        _clock_fails_after_the_answer(monkeypatch, transport)

    with (
        caplog.at_level(logging.WARNING),
        pytest.raises((ValueError, AccountRoutingError)) as caught,
    ):
        await _send(model, streamed)

    attempt_id, attempt_account, state, _cost, outcome = _attempts(path)[-1]
    assert attempt_account == account
    assert refused
    assert len(transport.calls) == 2
    assert state == "open"
    assert _block_reason(path, account) is None
    # One WARNING for the one refused write, held or not, with its code, account and attempt.
    (warning,) = _refusal_warnings(caplog)
    assert code.value in warning and account in warning and attempt_id in warning
    assert CANARY not in caplog.text
    pending = router_module.get_router()._pending_blocks
    if not clock_fails:
        assert caught.value.code is RouterErrorCode.AUTH_FAILED
        assert outcome == "auth_required"
        assert pending[account][0] == "auth_required"
        return
    assert pending == {}
    if streamed:
        # The streamed failure is retryable, and the retry's reservation reads the same clock.
        assert type(caught.value) is ValueError
        assert outcome is None
    else:
        assert caught.value.code is RouterErrorCode.TRANSPORT_ERROR
        assert outcome == "transport_error"


@pytest.mark.asyncio
@STREAMED
@CLOCK
async def test_a_clock_that_fails_after_a_billing_rejection_writes_and_holds_no_block(
    monkeypatch, tmp_path, streamed, clock_fails
):
    path = _install_accounts(monkeypatch, tmp_path)
    model, transport = _routed_model(monkeypatch, [_billing("credit_balance_low"), _response()])
    model.endpoint.retry_config = RetryConfig(max_retries=2, base_delay=0.01, jitter=False)
    if clock_fails:
        _clock_fails_after_the_answer(monkeypatch, transport)

    with pytest.raises((ValueError, AccountRoutingError)) as caught:
        await _call(model, uuid4(), streamed)

    _attempt_id, account, state, _cost, outcome = _attempts(path)[-1]
    assert len(transport.calls) == 1
    if not clock_fails:
        assert caught.value.code is RouterErrorCode.REQUEST_REJECTED
        assert caught.value.billing_block == "credit_balance_low"
        assert state == "settled"
        assert _block_reason(path, account) == "credit_balance_low"
        return
    assert state == "open"
    assert _block_reason(path, account) is None
    assert router_module.get_router()._pending_blocks == {}
    if streamed:
        assert type(caught.value) is ValueError
        assert outcome is None
    else:
        assert caught.value.code is RouterErrorCode.TRANSPORT_ERROR
        assert outcome == "transport_error"


@pytest.mark.asyncio
@STREAMED
@pytest.mark.parametrize("refusal", ["refused-401-block", "billing"])
async def test_a_clock_that_answers_again_lets_one_more_refused_request_block_the_account(
    monkeypatch, tmp_path, streamed, refusal
):
    if refusal == "billing":
        path = _install_accounts(monkeypatch, tmp_path)
        responses = [_billing("credit_balance_low"), _billing("credit_balance_low")]
        model, transport = _routed_model(monkeypatch, responses)
        reason, final = "credit_balance_low", RouterErrorCode.REQUEST_REJECTED
        owner = uuid4()

        async def send():
            # One scope, so the next request keeps the account the refused one was bound to.
            await _call(model, owner, streamed)

    else:
        path, model, transport, _warm = await _prime(
            monkeypatch, tmp_path, [_unauthorized(), _unauthorized()]
        )
        _refuse_next(monkeypatch, "block", RouterErrorCode.LEDGER_BUSY)
        reason, final = "auth_required", RouterErrorCode.AUTH_FAILED

        async def send():
            await _send(model, streamed)

    model.endpoint.retry_config = RetryConfig(max_retries=2, base_delay=0.01, jitter=False)
    sent = len(transport.calls)
    _clock_fails_after_the_answer(monkeypatch, transport, reads=1)

    if streamed:
        # The stream's retry reserves the same account once the clock answers again.
        with pytest.raises(AccountRoutingError) as caught:
            await send()
    else:
        # The request path does not retry: the next request is the one that sends again.
        with pytest.raises(AccountRoutingError) as first:
            await send()
        assert first.value.code is RouterErrorCode.TRANSPORT_ERROR
        with pytest.raises(AccountRoutingError) as caught:
            await send()

    accounts = {row[1] for row in _attempts(path)[-2:]}
    assert len(accounts) == 1
    (account,) = accounts
    assert len(transport.calls) == sent + 2
    assert caught.value.code is final
    assert _block_reason(path, account) == reason
    assert router_module.get_router()._pending_blocks == {}
