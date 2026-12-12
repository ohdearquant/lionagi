# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Private SQLite accounting for routed provider attempts (ADR-0126 D4)."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cmp_to_key
from pathlib import Path
from typing import Generic, TypeVar, cast
from uuid import UUID, uuid5

from lionagi.ln import now_utc
from lionagi.ln.concurrency import move_on_after, run_sync
from lionagi.service.accounts._types import (
    _BILLING_BLOCKS,
    _PROVIDER_ERROR_TYPES,
    _REASON_RE,
    _REJECTION_CLASSES,
    INT64_MAX,
    AccountRoutingError,
    AccountSpec,
    CompleteUsage,
    Evidence,
    PricingInputs,
    ProvenNotSent,
    Quote,
    RejectionZero,
    Reservation,
    RouterErrorCode,
    Scope,
    SettleResult,
    StreamUsageEstimate,
    UnknownOutcome,
    _check_member,
    _validate_reason,
)

__all__ = ("CredentialLedger", "AccountStatus", "default_ledger_path")

_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")
_MONTH_RE = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])\Z")
_INT64_MIN = -(INT64_MAX + 1)
_TABLES = {"account", "month", "binding", "attempt", "adjustment"}
# Attempt columns added after a ledger could already exist; opening an older ledger adds them.
_REJECTION_COLUMNS = ("provider_error_type", "rejection_class")
_EVIDENCE_COLUMNS = ("settlement_evidence_json", "http_status")
_T = TypeVar("_T")
_LOGGER = logging.getLogger("lionagi.service.accounts._ledger")  # its name before the move
# How long one ledger call waits for a worker thread before it is refused as busy. The
# bound covers admission only; the SQLite lock wait is set by busy_timeout_s.
_ADMISSION_BOUND_S = 5.0
# Expired rows are deleted by text order with a margin wider than an offset moves the text (a day),
# so an isoformat() row goes only after it expired; a row lost early only loses a routing hint.
_WARM_PURGE_MARGIN = timedelta(hours=25)
# An open reservation older than this with no settlement is closed at zero cost by the next admission
# of its provider (ADR-0126 Amendment 11). One reservation covers one provider call, and the longest
# call a ledger has settled took under ten minutes, so two hours is far past any live call.
_OPEN_LEASE = timedelta(hours=2)
_LEASE_NAMESPACE = UUID("5f0d3c0e-8a54-5c52-9d63-3b0b6c3f2a11")
_LEASE_EXPIRY_KIND = "lease-expiry"
_LEASE_LATE_KIND = "lease-late"
_PROBE_UNBLOCK_NAMESPACE = UUID("9031e8e8-a6f0-573f-8e35-6dd1b341cbe0")


def _lease_adjustment_id(kind: str, attempt_id: object) -> UUID:
    """The adjustment id for a lease record of this attempt; the one place the key is built."""
    return uuid5(_LEASE_NAMESPACE, f"{kind}:{attempt_id}")


def _late_correction_id(attempt_id: UUID, ordinal: int) -> UUID:
    """Id of the ordinal-th late correction on a lease-closed attempt, counting from 1."""
    kind = _LEASE_LATE_KIND if ordinal == 1 else f"{_LEASE_LATE_KIND}-{ordinal}"
    return _lease_adjustment_id(kind, attempt_id)


class _TimedCall(Generic[_T]):
    """Run an operation in a worker thread and record when it started and finished.

    The operation's result or error is kept here and the call itself returns normally,
    so a caller whose wait was cancelled can still read the outcome of a write that ran.
    """

    __slots__ = ("operation", "started_at", "finished_at", "result", "error")

    def __init__(self, operation: Callable[[], _T]) -> None:
        self.operation = operation
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.result: _T | None = None
        self.error: Exception | None = None

    def __call__(self) -> None:
        self.started_at = time.monotonic()
        try:
            self.result = self.operation()
        except Exception as exc:
            self.error = exc
        finally:
            self.finished_at = time.monotonic()


@dataclass(frozen=True, slots=True)
class AccountStatus:
    """Accounting totals for one provider account in one UTC month."""

    provider: str
    name: str
    month_utc: str
    budget_nusd: int | None
    settled_nusd: int
    adjustments_nusd: int
    open_ceiling_nusd: int
    open_attempts: int
    block_reason: str | None


def default_ledger_path() -> Path:
    """Return the private ledger path beside the global settings file."""
    return Path.home() / ".lionagi" / "credential-ledger.sqlite3"


@contextmanager
def _transaction(connection: sqlite3.Connection) -> Iterator[None]:
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise


def _routing_error(
    code: RouterErrorCode,
    *,
    account: str | None = None,
    attempt_id: UUID | None = None,
    billing_block: str | None = None,
    block_reason: str | None = None,
) -> AccountRoutingError:
    return AccountRoutingError(
        code,
        account=account,
        attempt_id=attempt_id,
        billing_block=billing_block,
        block_reason=block_reason,
    )


def _checked_int(value: object, *, minimum: int, maximum: int, label: str) -> int:
    if type(value) is not int or value < minimum or value > maximum:
        raise ValueError(f"invalid {label}")
    return value


def _account_total_in_range(settled: int, adjustments: int, opened: int) -> bool:
    """Whether an account's month, in these three parts, is one the ledger can read back.

    ``_spend_parts`` refuses a month whose settled spend, adjustments or open reservations fall
    outside a signed 64-bit integer, or whose settled spend plus adjustments is negative, and
    ``status()`` also refuses one whose three parts together pass ``INT64_MAX``. Every write is
    checked against this range before it lands, so no write leaves a month unreadable.
    """
    return (
        0 <= settled <= INT64_MAX
        and _INT64_MIN <= adjustments <= INT64_MAX
        and 0 <= opened <= INT64_MAX
        and settled + adjustments >= 0
        and settled + adjustments + opened <= INT64_MAX
    )


def _require_account_total(
    settled: int, adjustments: int, opened: int, *, account: str, attempt_id: UUID | None
) -> None:
    """Refuse with ``budget_exhausted`` a write that would leave the month out of range.

    The caller passes the three parts as they would stand after its write.
    """
    if not _account_total_in_range(settled, adjustments, opened):
        raise _routing_error(
            RouterErrorCode.BUDGET_EXHAUSTED, account=account, attempt_id=attempt_id
        )


def _validate_source(source_ref: object) -> str:
    if not isinstance(source_ref, str) or not source_ref or len(source_ref) > 512:
        raise ValueError("invalid source reference")
    return source_ref


def _validate_month(month_utc: object) -> str:
    if not isinstance(month_utc, str) or _MONTH_RE.fullmatch(month_utc) is None:
        raise ValueError("invalid UTC month")
    return month_utc


def _month_and_iso(clock: Callable[[], datetime]) -> tuple[str, str]:
    value = clock()
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("clock must return an aware datetime")
    value = value.astimezone(UTC)
    # A month is a credit period, which starts when the provider refreshes the credit at 00:00 UTC
    # on a calendar month's last day (ADR-0126 Amendment 3): the one keyed 2026-11 runs from
    # 2026-10-31T00:00Z to 2026-11-30T00:00Z.
    return (value + timedelta(days=1)).strftime("%Y-%m"), value.isoformat()


def _aware_instant(value: object) -> datetime | None:
    """Parse stored text as an instant; None unless it is ISO text carrying an offset."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _clear_warm_prefix(connection: sqlite3.Connection, provider: str, account: str) -> None:
    """Forget every warm-prefix record of one account."""
    connection.execute(
        "DELETE FROM warm_prefix WHERE provider = ? AND account = ?",
        (provider, account),
    )


def _block_billing_rejection(
    connection: sqlite3.Connection, provider: str, account: str, reason: str
) -> None:
    """Block an account for a billing rejection without replacing an existing reason."""
    connection.execute(
        "UPDATE account SET block_reason = COALESCE(block_reason, ?) "
        "WHERE provider = ? AND name = ?",
        (reason, provider, account),
    )


def _warm_accounts(
    connection: sqlite3.Connection, provider: str, cert: str, now: datetime
) -> set[str]:
    """Return the accounts holding an unexpired warm-prefix record for ``cert``.

    A record whose expiry is not offset-carrying ISO text counts as absent.
    """
    rows = connection.execute(
        "SELECT account, expires_at FROM warm_prefix WHERE provider = ? AND cert = ?",
        (provider, cert),
    ).fetchall()
    names: set[str] = set()
    for name, expires_at in rows:
        expiry = _aware_instant(expires_at)
        if expiry is not None and expiry > now:
            names.add(name)
    return names


def _record_warm_prefix(
    connection: sqlite3.Connection,
    provider: str,
    account: str,
    cert: str,
    usage: CompleteUsage,
    created_at: object,
    hour_after_key: bool,
    server_tools: bool,
) -> None:
    """Record or refresh the warm prefix a completed attempt shows for its account.

    A one-hour cache write stores the stable prefix length (unknown when the request
    carried a later cache point or server tools); a request with no write whose cache
    read equals the stored length refreshes the expiry. Nothing is recorded for a
    blocked account or an attempt time that is not an aware instant.
    """
    state = connection.execute(
        "SELECT block_reason FROM account WHERE provider = ? AND name = ?",
        (provider, account),
    ).fetchone()
    if state is None or state[0] is not None:
        return
    started = _aware_instant(created_at)
    if started is None:
        return
    expires = started + timedelta(hours=1)
    stored = connection.execute(
        "SELECT stable_tokens, expires_at FROM warm_prefix "
        "WHERE provider = ? AND account = ? AND cert = ?",
        (provider, account, cert),
    ).fetchone()
    stored_expiry = _aware_instant(stored[1]) if stored is not None else None
    if stored_expiry is None:
        stored = None
    if usage.cache_write_1h_tokens > 0:
        new_stable: int | None = None
        if not (hour_after_key or server_tools):
            new_stable = usage.cache_read_input_tokens + usage.cache_write_1h_tokens
        if stored is None:
            stable, expiry = new_stable, expires
        else:
            stable = new_stable if new_stable is not None else stored[0]
            expiry = max(stored_expiry, expires)
    else:
        if server_tools or stored is None or stored[0] is None:
            return
        if usage.cache_read_input_tokens != stored[0]:
            return
        stable, expiry = stored[0], max(stored_expiry, expires)
    connection.execute(
        "DELETE FROM warm_prefix WHERE provider = ? AND expires_at < ?",
        (provider, (started - _WARM_PURGE_MARGIN).astimezone(UTC).isoformat()),
    )
    connection.execute(
        "INSERT OR REPLACE INTO warm_prefix(provider, account, cert, stable_tokens, expires_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (provider, account, cert, stable, expiry.isoformat()),
    )


def _validate_quote(quote: Quote) -> None:
    if not isinstance(quote, Quote):
        raise AccountRoutingError(RouterErrorCode.UNSUPPORTED_PRICING)
    if (
        type(quote.ceiling_nusd) is not int
        or not 1 <= quote.ceiling_nusd <= INT64_MAX
        or not isinstance(quote.price_revision, str)
        or not quote.price_revision
        or not isinstance(quote.requested_model, str)
        or not quote.requested_model
        or not isinstance(quote.request_digest, str)
        or _DIGEST_RE.fullmatch(quote.request_digest) is None
    ):
        raise AccountRoutingError(RouterErrorCode.UNSUPPORTED_PRICING)


def _usage_json(evidence: CompleteUsage) -> tuple[str, str | None]:
    for name in (
        "input_tokens",
        "cache_read_input_tokens",
        "cache_write_5m_tokens",
        "cache_write_1h_tokens",
        "output_tokens",
    ):
        value = getattr(evidence, name)
        if type(value) is not int or value < 0:
            raise ValueError(f"invalid {name}")
    _checked_int(evidence.cost_nusd, minimum=0, maximum=INT64_MAX, label="cost")
    if not isinstance(evidence.served_model, str) or not evidence.served_model:
        raise ValueError("invalid served model")
    usage = {
        "served_model": evidence.served_model,
        "input_tokens": evidence.input_tokens,
        "cache_read_input_tokens": evidence.cache_read_input_tokens,
        "cache_write_5m_tokens": evidence.cache_write_5m_tokens,
        "cache_write_1h_tokens": evidence.cache_write_1h_tokens,
        "output_tokens": evidence.output_tokens,
    }
    request_id = evidence.request_id
    if not isinstance(request_id, str) or _REQUEST_ID_RE.fullmatch(request_id) is None:
        request_id = None
    return json.dumps(usage, sort_keys=True, separators=(",", ":")), request_id


def _sum_rows(rows: list[tuple[int]]) -> int:
    return sum(row[0] for row in rows)


def _canonical_json(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _probe_reservation(
    value: str | None,
) -> tuple[tuple[str, str | None, int | None, int | None], str | None]:
    """Read the observed block identity and the ordinary pricing envelope."""
    try:
        snapshot = json.loads(value or "null")
        if not isinstance(snapshot, list) or len(snapshot) not in (3, 4, 5):
            raise ValueError("invalid probe reservation")
        block, unblock, quote = snapshot[:3]
        failure = snapshot[3] if len(snapshot) >= 4 else None
        generation = (
            _checked_int(snapshot[4], minimum=0, maximum=INT64_MAX, label="block generation")
            if len(snapshot) == 5
            else None
        )
        block = _validate_reason(block)
        if unblock is not None and str(UUID(unblock)) != unblock:
            raise ValueError("invalid unblock adjustment")
        if quote is not None and not isinstance(quote, str):
            raise ValueError("invalid probe quote")
        if failure is not None:
            _checked_int(failure, minimum=1, maximum=INT64_MAX, label="probe failure sequence")
    except (TypeError, ValueError, AttributeError):
        raise _routing_error(RouterErrorCode.LEDGER_UNAVAILABLE) from None
    return (block, unblock, failure, generation), quote


def _stored_evidence(
    value: str | None,
    *,
    revision: str,
    model: str,
    outcome: str | None,
    cost: int | None,
    provider_error_type: str | None,
    rejection_class: str | None,
    request_id: str | None,
    probe: bool = False,
) -> dict[str, object] | None:
    """Read and validate the complete versioned settlement envelope."""
    if value is None:
        return None
    try:

        def pairs(items):
            result = {}
            for key, item in items:
                if key in result:
                    raise ValueError("duplicate key")
                result[key] = item
            return result

        def reject_float(_):
            raise ValueError("float")

        envelope = json.loads(
            value, object_pairs_hook=pairs, parse_float=reject_float, parse_constant=reject_float
        )
        top = {
            "schema_version",
            "rule_revision",
            "quote",
            "basis",
            "origin",
            "source_ref",
            "first_failure",
            "evidence",
        }
        if not isinstance(envelope, dict) or set(envelope) != top:
            raise ValueError("envelope keys")
        if type(envelope["schema_version"]) is not int or envelope["schema_version"] != 1:
            raise ValueError("version")
        if envelope["rule_revision"] != "adr0126-am9-2026-11-02-v1":
            raise ValueError("revision")
        quote = envelope["quote"]
        if quote is not None:
            if not isinstance(quote, dict) or set(quote) != {
                "requested_model",
                "price_revision",
                "pricing_inputs",
                "quote_origin",
            }:
                raise ValueError("quote")
            if quote["requested_model"] != model or quote["price_revision"] != revision:
                raise ValueError("quote identity")
            pi = quote["pricing_inputs"]
            if not isinstance(pi, dict) or set(pi) != {
                "output_bound",
                "cache_ttls",
                "single_ttl",
                "feature_profile",
                "tier_selector",
                "output_rate_max",
            }:
                raise ValueError("pricing inputs")
            _checked_int(pi["output_bound"], minimum=1, maximum=INT64_MAX, label="output bound")
            if type(pi["cache_ttls"]) is not list or pi["cache_ttls"] not in (
                [],
                ["1h"],
                ["5m"],
                ["5m", "1h"],
            ):
                raise ValueError("TTLs")
            if pi["single_ttl"] != (pi["cache_ttls"][0] if len(pi["cache_ttls"]) == 1 else None):
                raise ValueError("single TTL")
            if (
                pi["feature_profile"] != "messages_standard_v1"
                or pi["tier_selector"] != "max_applicable_at_reserve"
            ):
                raise ValueError("selector")
            rate = pi["output_rate_max"]
            if not isinstance(rate, dict) or set(rate) != {"numerator", "denominator"}:
                raise ValueError("rate")
            _checked_int(rate["numerator"], minimum=0, maximum=INT64_MAX, label="rate")
            _checked_int(rate["denominator"], minimum=1, maximum=INT64_MAX, label="rate")
            if math.gcd(rate["numerator"], rate["denominator"]) != 1:
                raise ValueError("unreduced rate")
            if quote["quote_origin"] not in ("reservation", "operator"):
                raise ValueError("quote origin")
        basis = envelope["basis"]
        if basis is None:
            if any(
                envelope[key] is not None
                for key in ("origin", "source_ref", "first_failure", "evidence")
            ):
                raise ValueError("open envelope")
        else:
            if basis not in ("rejection_zero", "stream_usage_estimate") or envelope[
                "origin"
            ] not in ("runtime", "operator"):
                raise ValueError("basis/origin")
            if outcome != basis:
                raise ValueError("outcome")
            if (envelope["origin"] == "runtime") != (envelope["source_ref"] is None):
                raise ValueError("source reference")
            if envelope["origin"] == "operator":
                source = envelope["source_ref"]
                if (
                    not isinstance(source, str)
                    or re.fullmatch(
                        r"evidence:[A-Za-z0-9][A-Za-z0-9._-]{0,127}", source, flags=re.ASCII
                    )
                    is None
                ):
                    raise ValueError("operator source reference")
            first = envelope["first_failure"]
            if not isinstance(first, dict) or set(first) != {
                "reason",
                "provider_error_type",
                "rejection_class",
            }:
                raise ValueError("first failure")
            if first["reason"] is not None and (
                not isinstance(first["reason"], str)
                or _REASON_RE.fullmatch(first["reason"]) is None
            ):
                raise ValueError("first reason")
            _check_member(
                "provider_error_type", first["provider_error_type"], _PROVIDER_ERROR_TYPES
            )
            _check_member("rejection_class", first["rejection_class"], _REJECTION_CLASSES)
            ev = envelope["evidence"]
            if basis == "rejection_zero":
                if not isinstance(ev, dict) or set(ev) != {
                    "http_status",
                    "provider_error_type",
                    "rejection_class",
                    "original_reason",
                    "cost_nusd",
                }:
                    raise ValueError("rejection evidence")
                _checked_int(ev["http_status"], minimum=100, maximum=599, label="status")
                _checked_int(ev["cost_nusd"], minimum=0, maximum=INT64_MAX, label="cost")
                _check_member(
                    "provider_error_type", ev["provider_error_type"], _PROVIDER_ERROR_TYPES
                )
                _check_member("rejection_class", ev["rejection_class"], _REJECTION_CLASSES)
                expected = (
                    (400, "invalid_request_error", "request_rejected")
                    if ev["http_status"] == 400
                    else (529, "overloaded_error", "provider_error")
                    if ev["http_status"] == 529
                    else None
                )
                if (
                    expected is None
                    or (ev["http_status"], ev["provider_error_type"], ev["original_reason"])
                    != expected
                    or ev["cost_nusd"] != 0
                ):
                    raise ValueError("rejection values")
                if cost != 0:
                    raise ValueError("rejection row cost")
                prior_reason = first["reason"]
                if probe:
                    if (
                        prior_reason not in (None, ev["original_reason"])
                        or first["provider_error_type"] not in (None, ev["provider_error_type"])
                        or provider_error_type != ev["provider_error_type"]
                        or any(
                            cls is not None
                            for cls in (
                                first["rejection_class"],
                                ev["rejection_class"],
                                rejection_class,
                            )
                        )
                    ):
                        raise ValueError("probe rejection diagnostics")
                elif ev["http_status"] == 400:
                    if prior_reason is None and ev["rejection_class"] is None:
                        raise ValueError("missing normalized rejection class")
                    if prior_reason not in (None, "request_rejected"):
                        raise ValueError("rejection first reason")
                    if first["provider_error_type"] not in (None, "invalid_request_error"):
                        raise ValueError("rejection first type")
                    expected_type = first["provider_error_type"] or "invalid_request_error"
                    expected_class = (
                        first["rejection_class"]
                        if prior_reason == "request_rejected"
                        else ev["rejection_class"]
                    )
                    if (provider_error_type, rejection_class) != (expected_type, expected_class):
                        raise ValueError("rejection columns")
                elif (
                    ev["rejection_class"] is not None
                    or prior_reason not in (None, "provider_error")
                    or (first["provider_error_type"], first["rejection_class"]) != (None, None)
                    or (provider_error_type, rejection_class)
                    != (
                        first["provider_error_type"],
                        first["rejection_class"],
                    )
                ):
                    raise ValueError("overload columns")
            else:
                expected = {
                    "original_reason",
                    "served_model",
                    "counts",
                    "request_id",
                    "pricing_inputs",
                    "quote_origin",
                    "rates",
                    "observed_cost_nusd",
                    "margin_tokens",
                    "margin_nusd",
                    "cost_nusd",
                }
                if not isinstance(ev, dict) or set(ev) != expected or quote is None:
                    raise ValueError("stream evidence")
                counts = ev["counts"]
                count_names = {
                    "input_tokens",
                    "cache_read_input_tokens",
                    "cache_write_5m_tokens",
                    "cache_write_1h_tokens",
                    "output_tokens",
                }
                if not isinstance(counts, dict) or set(counts) != count_names:
                    raise ValueError("counts")
                for name, count in counts.items():
                    _checked_int(count, minimum=0, maximum=INT64_MAX, label=name)
                for name in ("observed_cost_nusd", "margin_tokens", "margin_nusd", "cost_nusd"):
                    _checked_int(ev[name], minimum=0, maximum=INT64_MAX, label=name)
                if ev["cost_nusd"] != ev["observed_cost_nusd"] + ev["margin_nusd"]:
                    raise ValueError("stream amount")
                if (
                    ev["quote_origin"] not in ("reservation", "operator")
                    or ev["served_model"] != model
                ):
                    raise ValueError("stream provenance")
                if envelope["origin"] == "runtime" and ev["quote_origin"] != "reservation":
                    raise ValueError("runtime quote provenance")
                if (
                    ev["pricing_inputs"] != quote["pricing_inputs"]
                    or ev["quote_origin"] != quote["quote_origin"]
                ):
                    raise ValueError("stream quote correspondence")
                rates = ev["rates"]
                rate_names = {"input", "cache_read", "cache_write_5m", "cache_write_1h", "output"}
                if not isinstance(rates, dict) or set(rates) != rate_names:
                    raise ValueError("rates")
                for rate in rates.values():
                    if not isinstance(rate, dict) or set(rate) != {"numerator", "denominator"}:
                        raise ValueError("rate")
                    _checked_int(rate["numerator"], minimum=0, maximum=INT64_MAX, label="rate")
                    _checked_int(rate["denominator"], minimum=1, maximum=INT64_MAX, label="rate")
                    if math.gcd(rate["numerator"], rate["denominator"]) != 1:
                        raise ValueError("unreduced rate")
                envelope_request_id = ev["request_id"]
                if envelope_request_id is not None and (
                    not isinstance(envelope_request_id, str)
                    or _REQUEST_ID_RE.fullmatch(envelope_request_id) is None
                ):
                    envelope_request_id = None
                if ev["original_reason"] not in {
                    "cancelled",
                    "stream_closed",
                    "transport_error",
                    "stream_truncated",
                    "stream_error",
                }:
                    raise ValueError("stream reason")
                prior_reason = first["reason"]
                if prior_reason is not None and prior_reason != ev["original_reason"]:
                    raise ValueError("stream first reason")
                if (provider_error_type, rejection_class) != (
                    first["provider_error_type"],
                    first["rejection_class"],
                ):
                    raise ValueError("stream rejection columns")
                if request_id != envelope_request_id:
                    raise ValueError("stream request id")
                if cost != ev["cost_nusd"]:
                    raise ValueError("stream row cost")
        return envelope
    except Exception:
        raise _routing_error(RouterErrorCode.LEDGER_UNAVAILABLE) from None


def _pricing_inputs_dict(inputs: PricingInputs) -> dict[str, object]:
    return {
        "output_bound": inputs.output_bound,
        "cache_ttls": list(inputs.cache_ttls),
        "single_ttl": inputs.single_ttl,
        "feature_profile": inputs.feature_profile,
        "tier_selector": inputs.tier_selector,
        "output_rate_max": {
            "numerator": inputs.output_rate_max.numerator,
            "denominator": inputs.output_rate_max.denominator,
        },
    }


def _quote_envelope(quote: Quote) -> str:
    if quote.pricing_inputs is None:
        return ""
    return _canonical_json(
        {
            "schema_version": 1,
            "rule_revision": "adr0126-am9-2026-11-02-v1",
            "quote": {
                "requested_model": quote.requested_model,
                "price_revision": quote.price_revision,
                "pricing_inputs": _pricing_inputs_dict(quote.pricing_inputs),
                "quote_origin": "reservation",
            },
            "basis": None,
            "origin": None,
            "source_ref": None,
            "first_failure": None,
            "evidence": None,
        }
    )


def _stream_evidence_dict(evidence: StreamUsageEstimate) -> dict[str, object]:
    return {
        "original_reason": evidence.original_reason,
        "served_model": evidence.served_model,
        "counts": {
            name: getattr(evidence.counts, name)
            for name in (
                "input_tokens",
                "cache_read_input_tokens",
                "cache_write_5m_tokens",
                "cache_write_1h_tokens",
                "output_tokens",
            )
        },
        "request_id": evidence.request_id,
        "pricing_inputs": _pricing_inputs_dict(evidence.pricing_inputs),
        "quote_origin": evidence.quote_origin,
        "rates": {
            name: {
                "numerator": getattr(evidence.rates, name).numerator,
                "denominator": getattr(evidence.rates, name).denominator,
            }
            for name in ("input", "cache_read", "cache_write_5m", "cache_write_1h", "output")
        },
        "observed_cost_nusd": evidence.observed_cost_nusd,
        "margin_tokens": evidence.margin_tokens,
        "margin_nusd": evidence.margin_nusd,
        "cost_nusd": evidence.cost_nusd,
    }


class CredentialLedger:
    """Persist account bindings and attempt costs in a local SQLite file."""

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_s: float = 5.0,
        clock: Callable[[], datetime] | None = None,
        price_revisions: Mapping[str, object] | None = None,
        open_lease: timedelta = _OPEN_LEASE,
    ) -> None:
        if not isinstance(open_lease, timedelta) or open_lease <= timedelta(0):
            raise ValueError("open lease must be a positive duration")
        self.path = Path(path)
        self.open_lease = open_lease
        self.busy_timeout_s = busy_timeout_s
        self._clock = clock or (lambda: now_utc())
        from types import MappingProxyType

        self.price_revisions = MappingProxyType(dict(price_revisions or {}))

    async def _run(self, operation: Callable[[], _T]) -> _T:
        """Run one ledger operation in a worker thread.

        The wait for a worker thread is bounded by _ADMISSION_BOUND_S. If the operation never
        started when the bound fires, the call is refused as ledger_busy. If it started, its
        result or error is returned as usual, even when the bound fired while it ran. Each
        call emits one DEBUG event with its admission wait, SQLite wait and outcome.
        """
        call = _TimedCall(operation)
        requested_at = time.monotonic()
        outcome = "committed"
        try:
            with move_on_after(_ADMISSION_BOUND_S):
                await run_sync(call)
            if call.started_at is None:
                outcome = "ledger_busy"
                raise _routing_error(RouterErrorCode.LEDGER_BUSY)
            try:
                if call.error is not None:
                    raise call.error
                return cast(_T, call.result)
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" in message or "busy" in message:
                    outcome = "ledger_busy"
                    raise _routing_error(RouterErrorCode.LEDGER_BUSY) from None
                outcome = type(exc).__name__
                raise _routing_error(RouterErrorCode.LEDGER_UNAVAILABLE) from None
            except (sqlite3.DatabaseError, OSError) as exc:
                outcome = type(exc).__name__
                raise _routing_error(RouterErrorCode.LEDGER_UNAVAILABLE) from None
        except BaseException as exc:
            if outcome == "committed":
                outcome = type(exc).__name__
            raise
        finally:
            now = time.monotonic()
            fields: dict[str, object] = {
                "admission_wait_s": (call.started_at if call.started_at is not None else now)
                - requested_at,
                "outcome": outcome,
            }
            if call.started_at is not None:
                fields["sqlite_wait_s"] = (
                    call.finished_at if call.finished_at is not None else now
                ) - call.started_at
            _LOGGER.debug("credential ledger call finished", extra=fields)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(descriptor)
        connection = sqlite3.connect(
            self.path,
            isolation_level=None,
            timeout=self.busy_timeout_s,
        )
        try:
            connection.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_s * 1000)}")
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA journal_mode = DELETE")
            connection.execute("PRAGMA synchronous = FULL")
            self._ensure_schema(connection)
        except BaseException:
            connection.close()
            raise
        return connection

    @staticmethod
    def _table_names(connection: sqlite3.Connection) -> set[str]:
        return {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        }

    @staticmethod
    def _index_names(connection: sqlite3.Connection) -> set[str]:
        return {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }

    @staticmethod
    def _attempt_columns(connection: sqlite3.Connection) -> set[str]:
        return {row[1] for row in connection.execute('PRAGMA table_info("attempt")')}

    @staticmethod
    def _has_block_generation(connection: sqlite3.Connection) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM pragma_table_info('account') WHERE name = 'block_generation'"
            ).fetchone()
            is not None
        )

    def _ensure_schema(self, connection: sqlite3.Connection) -> None:
        # Unlocked, these reads can straddle another process's schema commit, so
        # they only let a complete ledger through, supplemental tables, indexes and
        # attempt columns included; every other answer is read again, together, under the
        # write lock before anything is refused or created.
        if (
            connection.execute("PRAGMA user_version").fetchone()[0] == 1
            and (_TABLES | {"warm_prefix", "probe_failure"}).issubset(self._table_names(connection))
            and {
                "warm_prefix_cert",
                "warm_prefix_expiry",
                "probe_failure_account",
                "attempt_settled_by_scope",
            }.issubset(self._index_names(connection))
            and set(_REJECTION_COLUMNS).issubset(self._attempt_columns(connection))
            and set(_EVIDENCE_COLUMNS).issubset(self._attempt_columns(connection))
            and self._has_block_generation(connection)
            and connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = 'account_block_generation'"
            ).fetchone()
        ):
            return

        # Supplemental tables and attempt columns can be added to an existing version 1
        # ledger. Check again under the lock because another process may have added them.
        # SQLite promotes an overflowing addition to REAL. The type check refuses that write.
        generation_column = """
            block_generation INTEGER NOT NULL DEFAULT 0
            CHECK (typeof(block_generation) = 'integer' AND block_generation >= 0)
            """
        supplemental_schema = (
            # Each expired hold asks for the first later settlement on its exact scope.
            "CREATE INDEX IF NOT EXISTS attempt_settled_by_scope "
            "ON attempt(provider, scope_kind, scope_id, created_at) WHERE state = 'settled'",
            """
            CREATE TABLE IF NOT EXISTS warm_prefix (
                provider TEXT NOT NULL,
                account TEXT NOT NULL,
                cert TEXT NOT NULL,
                stable_tokens INTEGER,
                expires_at TEXT NOT NULL,
                PRIMARY KEY (provider, account, cert),
                FOREIGN KEY (provider, account) REFERENCES account(provider, name)
            )
            """,
            "CREATE INDEX IF NOT EXISTS warm_prefix_cert ON warm_prefix (provider, cert)",
            "CREATE INDEX IF NOT EXISTS warm_prefix_expiry ON warm_prefix (provider, expires_at)",
            """
            CREATE TABLE IF NOT EXISTS probe_failure (
                seq INTEGER PRIMARY KEY,
                attempt_id TEXT NOT NULL UNIQUE,
                provider TEXT NOT NULL,
                account TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                http_status INTEGER CHECK (
                    http_status BETWEEN 100 AND 599 AND http_status NOT BETWEEN 200 AND 299
                ),
                provider_error_type TEXT,
                FOREIGN KEY (attempt_id) REFERENCES attempt(id),
                FOREIGN KEY (provider, account) REFERENCES account(provider, name)
            )
            """,
            "CREATE INDEX IF NOT EXISTS probe_failure_account ON probe_failure (provider, account)",
            # Count block writes even when billing preserves an existing reason or an operator
            # repeats it. A clear advances the generation only if there was a block.
            """
            CREATE TRIGGER IF NOT EXISTS account_block_generation
            AFTER UPDATE OF block_reason ON account
            WHEN NEW.block_reason IS NOT NULL OR OLD.block_reason IS NOT NULL
            BEGIN
                UPDATE account SET block_generation = OLD.block_generation + 1
                WHERE provider = NEW.provider AND name = NEW.name;
            END
            """,
        )

        with _transaction(connection):
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            tables = self._table_names(connection)
            if version == 1:
                if not _TABLES.issubset(tables):
                    raise _routing_error(RouterErrorCode.LEDGER_UNAVAILABLE)
                if not self._has_block_generation(connection):
                    connection.execute(f"ALTER TABLE account ADD COLUMN {generation_column}")
                for statement in supplemental_schema:
                    connection.execute(statement)
                columns = self._attempt_columns(connection)
                for column in _REJECTION_COLUMNS:
                    if column not in columns:
                        connection.execute(f'ALTER TABLE attempt ADD COLUMN "{column}" TEXT')
                columns = self._attempt_columns(connection)
                if "settlement_evidence_json" not in columns:
                    connection.execute(
                        'ALTER TABLE attempt ADD COLUMN "settlement_evidence_json" TEXT'
                    )
                if "http_status" not in columns:
                    connection.execute('ALTER TABLE attempt ADD COLUMN "http_status" INTEGER')
                return
            if version != 0 or tables:
                raise _routing_error(RouterErrorCode.LEDGER_UNAVAILABLE)
            connection.execute(
                f"""
                CREATE TABLE account (
                    provider TEXT NOT NULL,
                    name TEXT NOT NULL,
                    key_env TEXT NOT NULL,
                    block_reason TEXT,
                    {generation_column},
                    PRIMARY KEY (provider, name)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE month (
                    provider TEXT NOT NULL,
                    name TEXT NOT NULL,
                    month_utc TEXT NOT NULL,
                    budget_nusd INTEGER NOT NULL
                        CHECK (typeof(budget_nusd) = 'integer' AND budget_nusd > 0),
                    PRIMARY KEY (provider, name, month_utc),
                    FOREIGN KEY (provider, name) REFERENCES account(provider, name)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE binding (
                    scope_kind TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    account TEXT NOT NULL,
                    PRIMARY KEY (scope_kind, scope_id, provider),
                    FOREIGN KEY (provider, account) REFERENCES account(provider, name)
                )
                """
            )
            connection.execute(
                f"""
                CREATE TABLE attempt (
                    id TEXT PRIMARY KEY,
                    scope_kind TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    account TEXT NOT NULL,
                    month_utc TEXT NOT NULL,
                    ceiling_nusd INTEGER NOT NULL
                        CHECK (typeof(ceiling_nusd) = 'integer'
                               AND ceiling_nusd BETWEEN 1 AND {INT64_MAX}),
                    price_revision TEXT NOT NULL,
                    requested_model TEXT NOT NULL,
                    request_digest TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('open', 'settled')),
                    cost_nusd INTEGER,
                    usage_json TEXT,
                    request_id TEXT,
                    outcome TEXT,
                    created_at TEXT NOT NULL,
                    settled_at TEXT,
                    provider_error_type TEXT,
                    rejection_class TEXT,
                    settlement_evidence_json TEXT,
                    http_status INTEGER,
                    CHECK (
                        (state = 'settled' AND typeof(cost_nusd) = 'integer'
                         AND cost_nusd >= 0)
                        OR (state = 'open' AND cost_nusd IS NULL)
                    ),
                    FOREIGN KEY (provider, account) REFERENCES account(provider, name),
                    FOREIGN KEY (provider, account, month_utc)
                        REFERENCES month(provider, name, month_utc)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE adjustment (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL CHECK (
                        kind IN ('correction', 'reconciliation', 'unblock')
                    ),
                    attempt_id TEXT,
                    provider TEXT NOT NULL,
                    account TEXT NOT NULL,
                    month_utc TEXT,
                    delta_nusd INTEGER NOT NULL CHECK (typeof(delta_nusd) = 'integer'),
                    source_ref TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            # Every admission sums one account's month; without this each one scans
            # every attempt the file has ever held.
            connection.execute(
                "CREATE INDEX attempt_by_account_month "
                "ON attempt(provider, account, month_utc, state)"
            )
            connection.execute(
                "CREATE INDEX adjustment_by_account_month "
                "ON adjustment(provider, account, month_utc)"
            )
            for statement in supplemental_schema:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 1")

    @staticmethod
    def _spend_parts(
        connection: sqlite3.Connection,
        provider: str,
        account: str,
        month_utc: str,
    ) -> tuple[int, int, int, int]:
        settled = _sum_rows(
            connection.execute(
                """
                SELECT cost_nusd FROM attempt
                WHERE provider = ? AND account = ? AND month_utc = ? AND state = 'settled'
                """,
                (provider, account, month_utc),
            ).fetchall()
        )
        adjustments = _sum_rows(
            connection.execute(
                """
                SELECT delta_nusd FROM adjustment
                WHERE provider = ? AND account = ? AND month_utc = ? AND kind = 'correction'
                """,
                (provider, account, month_utc),
            ).fetchall()
        )
        open_rows = connection.execute(
            """
            SELECT ceiling_nusd FROM attempt
            WHERE provider = ? AND account = ? AND month_utc = ? AND state = 'open'
            """,
            (provider, account, month_utc),
        ).fetchall()
        opened = sum(row[0] for row in open_rows)
        scopes = connection.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT DISTINCT scope_kind, scope_id FROM attempt
                WHERE provider = ? AND account = ? AND month_utc = ? AND state = 'open'
                      AND scope_kind != 'probe'
            )
            """,
            (provider, account, month_utc),
        ).fetchone()[0]
        spent = settled + adjustments
        if settled > INT64_MAX or not _INT64_MIN <= adjustments <= INT64_MAX or opened > INT64_MAX:
            raise _routing_error(RouterErrorCode.LEDGER_UNAVAILABLE, account=account)
        if spent < 0:
            raise _routing_error(RouterErrorCode.LEDGER_UNAVAILABLE, account=account)
        return settled, adjustments, opened, scopes

    @staticmethod
    def _fits(settled: int, adjustments: int, opened: int, ceiling: int, budget: int) -> bool:
        return (
            _account_total_in_range(settled, adjustments, opened + ceiling)
            and settled + adjustments + opened + ceiling <= budget
        )

    @staticmethod
    def _ratio_order(
        left: tuple[AccountSpec, int, int, int],
        right: tuple[AccountSpec, int, int, int],
    ) -> int:
        left_spec, left_spent, left_open, left_scopes = left
        right_spec, right_spent, right_open, right_scopes = right
        left_total = left_spent + left_open
        right_total = right_spent + right_open
        difference = left_total * right_spec.budget_nusd - right_total * left_spec.budget_nusd
        if difference:
            return -1 if difference < 0 else 1
        if left_scopes != right_scopes:
            return -1 if left_scopes < right_scopes else 1
        if left_spec.name != right_spec.name:
            return -1 if left_spec.name < right_spec.name else 1
        return 0

    def _reconcile_open_attempt(
        self,
        connection: sqlite3.Connection,
        attempt_id: UUID,
        provider: str,
        account: str,
        month_utc: str,
        cost_nusd: int,
        adjustment_id: UUID,
        source_ref: str,
        settled_at: str,
    ) -> bool:
        """Close an open attempt and record its reconciliation adjustment atomically."""
        changed = connection.execute(
            """
            UPDATE attempt SET state = 'settled', cost_nusd = ?, usage_json = NULL,
                request_id = NULL, outcome = 'reconciled', settled_at = ?
            WHERE id = ? AND state = 'open'
            """,
            (cost_nusd, settled_at, str(attempt_id)),
        ).rowcount
        if not changed:
            return False
        self._insert_adjustment(
            connection,
            adjustment_id,
            "reconciliation",
            attempt_id,
            provider,
            account,
            month_utc,
            0,
            source_ref,
            settled_at,
        )
        return True

    def _close_and_record_expired_leases(
        self,
        connection: sqlite3.Connection,
        provider: str,
        names: Sequence[str],
        month_utc: str,
        now_iso: str,
    ) -> None:
        """Close, at zero cost, each open reservation of this month that outlived the lease.

        Runs inside the admission transaction, so a closed hold stops counting against the
        account in the same read that decides whether a new reservation fits. Each closure is
        a reconciliation adjustment whose source reference names the attempt, its age, its
        scope and whether the ledger holds a later settled attempt on that scope. Only the
        current month is read: an earlier month's open rows are left as they are.
        """
        now = _aware_instant(now_iso)
        if now is None:
            raise ValueError("admission timestamp must be an ISO datetime with a timezone")
        cutoff = now - self.open_lease
        for name in names:
            rows = connection.execute(
                """
                SELECT id, scope_kind, scope_id, created_at FROM attempt
                WHERE provider = ? AND account = ? AND month_utc = ? AND state = 'open'
                """,
                (provider, name, month_utc),
            ).fetchall()
            for attempt_id, scope_kind, scope_id, opened_at in rows:
                opened = _aware_instant(opened_at)
                if opened is None or opened >= cutoff:
                    continue
                later = connection.execute(
                    """
                    SELECT 1 FROM attempt
                    WHERE provider = ? AND scope_kind = ? AND scope_id = ?
                      AND state = 'settled' AND created_at > ? LIMIT 1
                    """,
                    (provider, scope_kind, scope_id, opened_at),
                ).fetchone()
                source_ref = (
                    f"lease expiry: open {int((now - opened).total_seconds())}s, lease "
                    f"{int(self.open_lease.total_seconds())}s; attempt {attempt_id}; "
                    f"scope {scope_kind}:{scope_id}; "
                    f"later settled attempt on this scope: {'yes' if later else 'no'}; "
                    "no provider usage seen by the ledger"
                )
                self._reconcile_open_attempt(
                    connection,
                    UUID(attempt_id),
                    provider,
                    name,
                    month_utc,
                    0,
                    _lease_adjustment_id(_LEASE_EXPIRY_KIND, attempt_id),
                    _validate_source(source_ref),
                    now_iso,
                )

    @staticmethod
    def _account_block(
        connection: sqlite3.Connection, provider: str, account: str
    ) -> tuple[str | None, str | None, int | None, int | None]:
        block = connection.execute(
            "SELECT block_reason, block_generation FROM account WHERE provider = ? AND name = ?",
            (provider, account),
        ).fetchone()
        last_clear = connection.execute(
            """
            SELECT id FROM adjustment
            WHERE provider = ? AND account = ? AND kind = 'unblock'
            ORDER BY rowid DESC LIMIT 1
            """,
            (provider, account),
        ).fetchone()
        # Failures are append-only. The integer primary key orders concurrent observations
        # for this account even when their UTC times match.
        last_failure = connection.execute(
            """
            SELECT seq FROM probe_failure
            WHERE provider = ? AND account = ? ORDER BY seq DESC LIMIT 1
            """,
            (provider, account),
        ).fetchone()
        return (
            None if block is None else block[0],
            None if last_clear is None else last_clear[0],
            None if last_failure is None else last_failure[0],
            None if block is None else block[1],
        )

    def _reserve_sync(
        self,
        scope: Scope,
        attempt_id: UUID,
        quote: Quote,
        accounts: Sequence[AccountSpec],
        cert: str | None = None,
    ) -> Reservation:
        _validate_quote(quote)
        if quote.pricing_inputs is not None:
            inputs = quote.pricing_inputs
            if not isinstance(inputs, PricingInputs):
                raise ValueError("invalid pricing inputs")
            inputs = PricingInputs(
                inputs.output_bound,
                inputs.cache_ttls,
                inputs.single_ttl,
                inputs.feature_profile,
                inputs.tier_selector,
                inputs.output_rate_max,
            )
            revision = self.price_revisions.get(quote.price_revision)
            if revision is None:
                raise _routing_error(RouterErrorCode.UNSUPPORTED_PRICING)
            model = revision.models.get(quote.requested_model)
            if model is None:
                raise _routing_error(RouterErrorCode.UNSUPPORTED_PRICING)
            if inputs.output_bound > model.max_output_tokens:
                raise ValueError("output bound exceeds model maximum")
            geo = max(revision.geo_multipliers.values())
            max_out = max(tier.output for tier in model.tiers) * geo
            if (inputs.output_rate_max.numerator, inputs.output_rate_max.denominator) != (
                max_out.numerator,
                max_out.denominator,
            ):
                raise ValueError("maximum output rate differs from retained revision")
            p_in = (
                max(
                    rate
                    for tier in model.tiers
                    for rate in (
                        tier.input,
                        tier.read,
                        *([tier.write_5m] if "5m" in inputs.cache_ttls else []),
                        *([tier.write_1h] if "1h" in inputs.cache_ttls else []),
                    )
                )
                * geo
            )
            expected_ceiling = model.max_input_tokens * p_in + inputs.output_bound * max_out
            expected_ceiling = (
                expected_ceiling.numerator + expected_ceiling.denominator - 1
            ) // expected_ceiling.denominator
            if quote.ceiling_nusd != expected_ceiling:
                raise ValueError("quote ceiling differs from retained pricing inputs")
        with closing(self._connect()) as connection:
            with _transaction(connection):
                if not accounts:
                    raise ValueError("at least one account is required")
                specs: dict[str, AccountSpec] = {}
                for spec in accounts:
                    if type(spec.budget_nusd) is not int or not 1 <= spec.budget_nusd <= INT64_MAX:
                        raise ValueError("invalid account budget")
                    previous = specs.get(spec.name)
                    if previous is not None and previous != spec:
                        raise _routing_error(
                            RouterErrorCode.ACCOUNT_CONFIG_CONFLICT,
                            account=spec.name,
                        )
                    specs[spec.name] = spec

                month_utc, created_at = _month_and_iso(self._clock)
                later = connection.execute(
                    "SELECT 1 FROM attempt WHERE month_utc > ? LIMIT 1", (month_utc,)
                ).fetchone()
                if later is not None:
                    raise _routing_error(RouterErrorCode.LEDGER_UNAVAILABLE)
                if connection.execute(
                    "SELECT 1 FROM attempt WHERE id = ?", (str(attempt_id),)
                ).fetchone():
                    raise _routing_error(
                        RouterErrorCode.DUPLICATE_ATTEMPT,
                        attempt_id=attempt_id,
                    )

                provider = scope.provider
                selected: AccountSpec | None = None
                probe_block = None
                if scope.kind == "probe":
                    (selected,) = specs.values()
                    probe_block = self._account_block(connection, provider, selected.name)
                    reason = probe_block[0]
                    if reason is None:
                        raise _routing_error(
                            RouterErrorCode.PROBE_ACCOUNT_NOT_BLOCKED,
                            account=selected.name,
                            attempt_id=attempt_id,
                        )
                    if reason not in _BILLING_BLOCKS:
                        try:
                            refusal = _routing_error(
                                RouterErrorCode.PROBE_BLOCK_NOT_BILLING,
                                account=selected.name,
                                attempt_id=attempt_id,
                                block_reason=reason,
                            )
                        except ValueError:
                            raise _routing_error(RouterErrorCode.LEDGER_UNAVAILABLE) from None
                        raise refusal

                for spec in specs.values():
                    existing = connection.execute(
                        "SELECT key_env FROM account WHERE provider = ? AND name = ?",
                        (provider, spec.name),
                    ).fetchone()
                    if existing is not None and existing[0] != spec.key_env:
                        raise _routing_error(
                            RouterErrorCode.ACCOUNT_CONFIG_CONFLICT,
                            account=spec.name,
                        )
                    month_row = connection.execute(
                        """
                        SELECT budget_nusd FROM month
                        WHERE provider = ? AND name = ? AND month_utc = ?
                        """,
                        (provider, spec.name, month_utc),
                    ).fetchone()
                    if month_row is not None and month_row[0] != spec.budget_nusd:
                        raise _routing_error(
                            RouterErrorCode.ACCOUNT_CONFIG_CONFLICT,
                            account=spec.name,
                        )
                    connection.execute(
                        "INSERT OR IGNORE INTO account(provider, name, key_env) VALUES (?, ?, ?)",
                        (provider, spec.name, spec.key_env),
                    )

                self._close_and_record_expired_leases(
                    connection, provider, list(specs), month_utc, created_at
                )
                quote_json = _quote_envelope(quote) or None
                binding = None
                if scope.kind != "probe":
                    binding = connection.execute(
                        """
                        SELECT account FROM binding
                        WHERE scope_kind = ? AND scope_id = ? AND provider = ?
                        """,
                        (scope.kind, str(scope.id), provider),
                    ).fetchone()

                if probe_block is not None:
                    assert selected is not None
                    reason, last_clear, last_failure, generation = probe_block
                    settled, adjustments, opened, _ = self._spend_parts(
                        connection, provider, selected.name, month_utc
                    )
                    if not self._fits(
                        settled, adjustments, opened, quote.ceiling_nusd, selected.budget_nusd
                    ):
                        raise _routing_error(
                            RouterErrorCode.BUDGET_EXHAUSTED,
                            account=selected.name,
                            attempt_id=attempt_id,
                        )
                    quote_json = _canonical_json(
                        [reason, last_clear, quote_json, last_failure, generation]
                    )
                elif binding is not None:
                    bound_name = binding[0]
                    selected = specs.get(bound_name)
                    account_state = connection.execute(
                        "SELECT block_reason FROM account WHERE provider = ? AND name = ?",
                        (provider, bound_name),
                    ).fetchone()
                    if selected is None or account_state is None or account_state[0] is not None:
                        raise _routing_error(
                            RouterErrorCode.ACCOUNT_BLOCKED,
                            account=bound_name,
                            attempt_id=attempt_id,
                            billing_block=(
                                account_state[0]
                                if account_state is not None
                                and account_state[0]
                                in ("credit_balance_low", "spend_limit_reached")
                                else None
                            ),
                        )
                    settled, adjustments, opened, _ = self._spend_parts(
                        connection, provider, bound_name, month_utc
                    )
                    budget_row = connection.execute(
                        """
                        SELECT budget_nusd FROM month
                        WHERE provider = ? AND name = ? AND month_utc = ?
                        """,
                        (provider, bound_name, month_utc),
                    ).fetchone()
                    budget = selected.budget_nusd if budget_row is None else budget_row[0]
                    if not self._fits(settled, adjustments, opened, quote.ceiling_nusd, budget):
                        raise _routing_error(
                            RouterErrorCode.BUDGET_EXHAUSTED,
                            account=bound_name,
                            attempt_id=attempt_id,
                        )
                else:
                    candidates: list[tuple[AccountSpec, int, int, int]] = []
                    blocked_count = 0
                    for spec in specs.values():
                        account_state = connection.execute(
                            "SELECT block_reason FROM account WHERE provider = ? AND name = ?",
                            (provider, spec.name),
                        ).fetchone()
                        if account_state is None or account_state[0] is not None:
                            blocked_count += 1
                            continue
                        settled, adjustments, opened, scope_count = self._spend_parts(
                            connection, provider, spec.name, month_utc
                        )
                        spent = settled + adjustments
                        if self._fits(
                            settled, adjustments, opened, quote.ceiling_nusd, spec.budget_nusd
                        ):
                            candidates.append((spec, spent, opened, scope_count))
                    if not candidates:
                        if blocked_count == len(specs):
                            raise _routing_error(
                                RouterErrorCode.ACCOUNT_BLOCKED,
                                attempt_id=attempt_id,
                            )
                        raise _routing_error(
                            RouterErrorCode.BUDGET_EXHAUSTED,
                            attempt_id=attempt_id,
                        )
                    ordered = sorted(candidates, key=cmp_to_key(self._ratio_order))
                    pool = ordered
                    if cert is not None:
                        # Prefer an account that holds a live warm prefix for this credential
                        # and stays within nine tenths of its budget after this reservation.
                        warm_names = _warm_accounts(
                            connection, provider, cert, datetime.fromisoformat(created_at)
                        )
                        warm = [
                            entry
                            for entry in ordered
                            if entry[0].name in warm_names
                            and 10 * (entry[1] + entry[2] + quote.ceiling_nusd)
                            <= 9 * entry[0].budget_nusd
                        ]
                        if warm:
                            pool = warm
                    selected = pool[0][0]
                    connection.execute(
                        """
                        INSERT INTO binding(scope_kind, scope_id, provider, account)
                        VALUES (?, ?, ?, ?)
                        """,
                        (scope.kind, str(scope.id), provider, selected.name),
                    )

                connection.execute(
                    """
                    INSERT OR IGNORE INTO month(provider, name, month_utc, budget_nusd)
                    VALUES (?, ?, ?, ?)
                    """,
                    (provider, selected.name, month_utc, selected.budget_nusd),
                )
                connection.execute(
                    """
                    INSERT INTO attempt(
                        id, scope_kind, scope_id, provider, account, month_utc,
                        ceiling_nusd, price_revision, requested_model, request_digest,
                        state, cost_nusd, created_at, settlement_evidence_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', NULL, ?, ?)
                    """,
                    (
                        str(attempt_id),
                        scope.kind,
                        str(scope.id),
                        provider,
                        selected.name,
                        month_utc,
                        quote.ceiling_nusd,
                        quote.price_revision,
                        quote.requested_model,
                        quote.request_digest,
                        created_at,
                        quote_json,
                    ),
                )
        return Reservation(attempt_id, scope, selected.name, month_utc, quote)

    async def reserve(
        self,
        scope: Scope,
        attempt_id: UUID,
        quote: Quote,
        accounts: Sequence[AccountSpec],
        *,
        cert: str | None = None,
    ) -> Reservation:
        """Reserve a quote and bind its scope before a provider request is sent.

        An unbound scope prefers an eligible account that holds a live warm prefix for
        ``cert``; a bound scope keeps its account and never reads warm-prefix state.
        """
        if scope.kind == "probe":
            raise ValueError("probe scope requires reserve_probe")
        return await self._run(lambda: self._reserve_sync(scope, attempt_id, quote, accounts, cert))

    async def reserve_probe(
        self, account: AccountSpec, attempt_id: UUID, quote: Quote
    ) -> Reservation:
        """Hold the ordinary quote on one billing-blocked Anthropic account without a binding."""
        scope = Scope("probe", attempt_id, "anthropic")
        return await self._run(lambda: self._reserve_sync(scope, attempt_id, quote, (account,)))

    def _validate_stream_estimate(
        self,
        evidence: StreamUsageEstimate,
        stored_envelope: dict[str, object] | None,
        stored_revision: str,
        stored_model: str,
    ) -> tuple[dict[str, object], dict[str, object]]:
        """Check a stream estimate against the quote stored at reservation.

        Returns the stored quote and the supplied pricing inputs. Raises ValueError when the
        estimate does not correspond to the reservation, is not the recomputed amount or
        lacks runtime provenance.
        """
        envelope = stored_envelope
        quote_obj = envelope.get("quote") if isinstance(envelope, dict) else None
        if not isinstance(quote_obj, dict):
            raise ValueError("stream estimate lacks a matching quote")
        if (
            quote_obj.get("price_revision") != stored_revision
            or quote_obj.get("requested_model") != stored_model
        ):
            raise ValueError("stored quote identity is inconsistent")
        revision = self.price_revisions.get(quote_obj.get("price_revision"))
        if revision is None:
            raise _routing_error(RouterErrorCode.UNSUPPORTED_PRICING)
        retained_inputs = quote_obj.get("pricing_inputs")
        supplied_inputs = _pricing_inputs_dict(evidence.pricing_inputs)
        if retained_inputs != supplied_inputs or stored_model != evidence.served_model:
            raise ValueError("stream estimate pricing inputs differ from reservation")
        from lionhub.providers.anthropic.accounts._pricing import stream_usage_estimate

        recomputed = stream_usage_estimate(
            revision,
            evidence.pricing_inputs,
            evidence.served_model,
            evidence.counts,
            evidence.request_id,
            evidence.original_reason,
        )
        if recomputed is None:
            raise ValueError("observed stream usage is not priceable")
        if recomputed != evidence:
            raise ValueError("stream estimate differs from recomputed amount")
        if evidence.quote_origin != "reservation" or evidence.cost_nusd > INT64_MAX:
            raise ValueError("invalid runtime stream estimate provenance")
        return quote_obj, supplied_inputs

    def _settle_after_lease_closure(
        self,
        connection: sqlite3.Connection,
        attempt_id: UUID,
        row: tuple[str, str, str],
        evidence: Evidence,
        cost_nusd: int,
        request_id: str | None,
        outcome: str,
        stored_envelope: dict[str, object] | None,
        stored_revision: str,
        stored_model: str,
    ) -> SettleResult | None:
        """Account for evidence that arrives after the lease closed its attempt at zero.

        None means the attempt was not closed by a lease, and the caller applies the ordinary
        rule for a settled row. Otherwise nothing here blocks the account:

        - typed zero evidence (not sent, rejection zero) agrees with the closure and changes
          nothing;
        - complete usage or a stream estimate is real spend and is recorded as one correction
          adjustment at its cost; a stream estimate first passes the checks the open-row path
          applies, so a mismatched one raises ValueError and writes nothing;
        - the recorded cost is the largest cost seen across late arrivals: an arrival above it
          writes a further correction for the difference, one at or below it writes nothing and
          one below it is logged.
        """
        provider, account, month_utc = row
        closure = connection.execute(
            "SELECT id FROM adjustment WHERE id = ? AND kind = 'reconciliation' AND attempt_id = ?",
            (str(_lease_adjustment_id(_LEASE_EXPIRY_KIND, attempt_id)), str(attempt_id)),
        ).fetchone()
        if closure is None:
            return None
        if isinstance(evidence, StreamUsageEstimate):
            self._validate_stream_estimate(evidence, stored_envelope, stored_revision, stored_model)
        elif not isinstance(evidence, CompleteUsage):
            return "already_settled"
        # The recorded cost is the sum of this attempt's late corrections. The first one keeps the
        # id the single-correction form used, so a row written under it is counted and a replay
        # of that evidence writes nothing; later ones are numbered from 2.
        recorded, count = 0, 0
        while True:
            earlier = self._adjustment_row(connection, _late_correction_id(attempt_id, count + 1))
            if earlier is None:
                break
            recorded += earlier[5]
            count += 1
        if cost_nusd <= recorded:
            if cost_nusd < recorded:
                _LOGGER.info(
                    "late evidence below the cost already recorded for a lease-closed attempt "
                    "is dropped: attempt %s, arrived %s nusd, recorded %s nusd",
                    attempt_id,
                    cost_nusd,
                    recorded,
                )
            return "already_settled"
        source_ref = _validate_source(
            f"late runtime evidence ({outcome}), origin runtime, for attempt {attempt_id} closed by "
            f"lease expiry (adjustment {closure[0]}); cost {cost_nusd} nusd, recorded before "
            f"{recorded} nusd; request {request_id or 'none'}"
        )
        # A correction is held to the range every other write is (_require_account_total), so
        # status() can still read the account after it lands.
        settled, adjustments, opened, _ = self._spend_parts(
            connection, provider, account, month_utc
        )
        _require_account_total(
            settled,
            adjustments + (cost_nusd - recorded),
            opened,
            account=account,
            attempt_id=attempt_id,
        )
        _, recorded_at = _month_and_iso(self._clock)
        self._insert_adjustment(
            connection,
            _late_correction_id(attempt_id, count + 1),
            "correction",
            attempt_id,
            provider,
            account,
            month_utc,
            cost_nusd - recorded,
            source_ref,
            recorded_at,
        )
        return "settled"

    @staticmethod
    def _check_settle_scope(
        probe: bool, scope_kind: str, provider: str, scope_id: str, attempt_id: UUID
    ) -> None:
        """Refuse a settlement whose kind does not match its reservation.

        A probe attempt settles only as a probe and a request attempt only as a request. A probe
        attempt also belongs to the Anthropic provider and carries its own id as its scope.
        """
        if probe != (scope_kind == "probe"):
            raise ValueError("settlement must match reservation kind")
        if probe and (provider != "anthropic" or scope_id != str(attempt_id)):
            raise _routing_error(RouterErrorCode.LEDGER_UNAVAILABLE)

    @staticmethod
    def _is_first_probe_result(probe: bool, state: str, old_outcome: str | None) -> bool:
        """Report whether this write is the first result recorded on an open probe attempt.

        Only the first result clears or keeps the account's block.
        """
        return probe and state == "open" and old_outcome is None

    @staticmethod
    def _probe_repeat_result(
        probe: bool,
        state: str,
        first_probe_result: bool,
        evidence: Evidence,
        http_status: int | None,
        old_status: int | None,
        account: str,
        attempt_id: UUID,
    ) -> SettleResult | None:
        """Decide a later write to a probe attempt that is still open.

        An unknown outcome leaves the attempt open, and an HTTP status that differs from the one
        already recorded is a settlement conflict. Returns None for any other write, which goes on
        to settle.
        """
        if not probe or state != "open" or first_probe_result:
            return None
        if isinstance(evidence, UnknownOutcome):
            return "still_open"
        if old_status is not None and http_status != old_status:
            raise _routing_error(
                RouterErrorCode.SETTLEMENT_CONFLICT,
                account=account,
                attempt_id=attempt_id,
            )
        return None

    @staticmethod
    def _read_probe_reservation(
        probe: bool, old_outcome: str | None, old_evidence_json: str | None
    ) -> tuple[tuple[str, str | None, int | None, int | None] | None, str | None]:
        """Read the block snapshot a probe attempt stored with its reservation.

        Returns the snapshot and the remaining stored evidence. An attempt that is not a probe, or
        whose outcome is rejection_zero, keeps its stored evidence as it is and has no snapshot.
        """
        if probe and old_outcome != "rejection_zero":
            return _probe_reservation(old_evidence_json)
        return None, old_evidence_json

    @staticmethod
    def _probe_replay_result(
        probe: bool,
        state: str,
        stored: tuple[str | None, int | None, str | None, int | None, str | None],
        current: tuple[str, int, str | None, int | None, str | None],
        account: str,
        attempt_id: UUID,
    ) -> SettleResult | None:
        """Decide a probe's write to an attempt that already holds a final record.

        ``stored`` and ``current`` are (outcome, cost, usage, HTTP status, provider error type).
        The same record written again changes nothing; any other record is a settlement conflict.
        Returns None when the write is not a probe's, the attempt has not settled, or its stored
        outcome is reconciled; the rest of the settlement then decides the write.
        """
        if not probe or state != "settled" or stored[0] == "reconciled":
            return None
        if stored == current:
            return "already_settled"
        raise _routing_error(
            RouterErrorCode.SETTLEMENT_CONFLICT,
            account=account,
            attempt_id=attempt_id,
        )

    @staticmethod
    def _rejection_compatible(
        evidence: RejectionZero,
        expected_reason: str,
        state: str,
        old_outcome: str | None,
        old_type: str | None,
        old_class: str | None,
        probe: bool,
    ) -> bool:
        """Decide whether a zero-cost rejection agrees with what an open attempt recorded.

        An attempt that is not open always agrees. An open one disagrees when it already holds a
        different outcome, when a 400 rejection meets an earlier provider error type other than
        invalid_request_error, or when a request's 529 rejection meets an earlier provider error
        type or rejection class. A probe's 529 rejection is not held to that last rule.
        """
        compatible = state != "open" or old_outcome is None or old_outcome == expected_reason
        if (
            state == "open"
            and evidence.http_status == 400
            and old_type not in (None, "invalid_request_error")
        ):
            compatible = False
        if (
            state == "open"
            and not probe
            and evidence.http_status == 529
            and (old_type is not None or old_class is not None)
        ):
            compatible = False
        return compatible

    @staticmethod
    def _check_probe_rejection(
        probe: bool,
        compatible: bool,
        evidence: RejectionZero,
        old_type: str | None,
        account: str,
        attempt_id: UUID,
    ) -> None:
        """Refuse a probe's zero-cost rejection that contradicts what the attempt recorded.

        A probe raises the settlement conflict at once; a request handles an incompatible
        rejection itself, so this check does nothing for one.
        """
        if probe and (not compatible or old_type not in (None, evidence.provider_error_type)):
            raise _routing_error(
                RouterErrorCode.SETTLEMENT_CONFLICT,
                account=account,
                attempt_id=attempt_id,
            )

    @staticmethod
    def _stored_rejection_fields(
        evidence: RejectionZero,
        old_outcome: str | None,
        old_type: str | None,
        old_class: str | None,
        probe: bool,
    ) -> tuple[str | None, str | None]:
        """Pick the rejection class and provider error type a zero-cost rejection leaves on the row.

        A probe keeps no rejection class and takes the error type the evidence carries. A request
        also keeps no class for a 529 rejection, and takes the evidence's error type only for a
        400 rejection.
        """
        stored_class = old_class if old_outcome == "request_rejected" else evidence.rejection_class
        if probe or evidence.http_status == 529:
            stored_class = None
        stored_type = (
            evidence.provider_error_type if probe or evidence.http_status == 400 else old_type
        )
        return stored_class, stored_type

    @staticmethod
    def _probe_disposition_due(
        first_probe_result: bool,
        conflict: tuple[str, str] | None,
        cost_nusd: int,
        ceiling: int,
    ) -> bool:
        """Decide whether the settlement clears or marks the account's block as a probe result.

        Only a probe's first result does, and only when the settlement raised no conflict and
        its cost stays within the ceiling.
        """
        return first_probe_result and conflict is None and cost_nusd <= ceiling

    def _settle_sync(
        self,
        attempt_id: UUID,
        evidence: Evidence,
        cert: str | None = None,
        hour_after_key: bool = False,
        server_tools: bool = False,
        http_status: int | None = None,
        billing_rejection: bool = False,
        *,
        probe: bool = False,
        probe_error_type: str | None = None,
    ) -> tuple[SettleResult, str | None, bool]:
        """Apply evidence and any billing or probe block disposition in one transaction."""
        usage_json: str | None = None
        request_id: str | None = None
        provider_error_type: str | None = None
        rejection_class: str | None = None
        cost_nusd: int
        outcome: str
        if isinstance(evidence, CompleteUsage):
            usage_json, request_id = _usage_json(evidence)
            cost_nusd = evidence.cost_nusd
            outcome = "complete"
        elif isinstance(evidence, ProvenNotSent):
            cost_nusd = 0
            outcome = "not_sent"
        elif isinstance(evidence, UnknownOutcome):
            outcome = _validate_reason(evidence.reason_code)
            _check_member(
                "provider_error_type", evidence.provider_error_type, _PROVIDER_ERROR_TYPES
            )
            _check_member("rejection_class", evidence.rejection_class, _REJECTION_CLASSES)
            provider_error_type = evidence.provider_error_type
            rejection_class = evidence.rejection_class
            cost_nusd = 0
        elif isinstance(evidence, RejectionZero):
            cost_nusd = 0
            outcome = "rejection_zero"
        elif isinstance(evidence, StreamUsageEstimate):
            cost_nusd = evidence.cost_nusd
            outcome = "stream_usage_estimate"
        else:
            raise ValueError("invalid settlement evidence")

        if probe:
            request_id = None
            rejection_class = None
            provider_error_type = probe_error_type

        with closing(self._connect()) as connection:
            conflict: tuple[str, str] | None = None
            result: SettleResult
            billing_reason: str | None = None
            cleared = False
            with _transaction(connection):
                row = connection.execute(
                    """
                    SELECT provider, account, month_utc, ceiling_nusd, state, cost_nusd,
                           usage_json, request_id, outcome, created_at,
                           provider_error_type, rejection_class, settlement_evidence_json,
                           price_revision, requested_model, scope_kind, scope_id, http_status
                    FROM attempt WHERE id = ?
                    """,
                    (str(attempt_id),),
                ).fetchone()
                if row is None:
                    raise LookupError(str(attempt_id))
                (
                    provider,
                    account,
                    month_utc,
                    ceiling,
                    state,
                    old_cost,
                    old_usage,
                    old_request,
                    old_outcome,
                    created_at,
                    old_type,
                    old_class,
                    old_evidence_json,
                    stored_revision,
                    stored_model,
                    scope_kind,
                    scope_id,
                    old_status,
                ) = row
                self._check_settle_scope(probe, scope_kind, provider, scope_id, attempt_id)
                first_probe_result = self._is_first_probe_result(probe, state, old_outcome)
                repeated = self._probe_repeat_result(
                    probe,
                    state,
                    first_probe_result,
                    evidence,
                    http_status,
                    old_status,
                    account,
                    attempt_id,
                )
                if repeated is not None:
                    return repeated, None, False
                probe_block, old_evidence_json = self._read_probe_reservation(
                    probe, old_outcome, old_evidence_json
                )
                stored_envelope = _stored_evidence(
                    old_evidence_json,
                    revision=stored_revision,
                    model=stored_model,
                    outcome=old_outcome,
                    cost=old_cost,
                    provider_error_type=old_type,
                    rejection_class=old_class,
                    request_id=old_request,
                    probe=probe,
                )
                replayed = self._probe_replay_result(
                    probe,
                    state,
                    (old_outcome, old_cost, old_usage, old_status, old_type),
                    (outcome, cost_nusd, usage_json, http_status, provider_error_type),
                    account,
                    attempt_id,
                )
                if replayed is not None:
                    return replayed, None, False
                if http_status is not None and state == "open":
                    connection.execute(
                        "UPDATE attempt SET http_status = COALESCE(http_status, ?) WHERE id = ?",
                        (http_status, str(attempt_id)),
                    )
                if (
                    state == "settled"
                    and old_outcome == "reconciled"
                    and not isinstance(evidence, UnknownOutcome)
                ):
                    late = self._settle_after_lease_closure(
                        connection,
                        attempt_id,
                        (provider, account, month_utc),
                        evidence,
                        cost_nusd,
                        request_id,
                        outcome,
                        stored_envelope,
                        stored_revision,
                        stored_model,
                    )
                    if late is not None:
                        return late, None, False
                    # An operator reconciliation is the attempt's final record. Runtime evidence
                    # arriving after it is not compared with it and changes nothing; a later
                    # correction takes a sourced adjustment (ADR-0126 Amendment 9 Decision 4).
                    # A late bill is logged so the spend it leaves out is visible (Amendment 13).
                    if cost_nusd > 0:
                        _LOGGER.warning(
                            "late runtime evidence after an operator reconciliation is not "
                            "recorded: attempt %s, reconciled %s nusd, arrived %s nusd",
                            attempt_id,
                            old_cost,
                            cost_nusd,
                        )
                    return "already_settled", None, False
                if isinstance(evidence, UnknownOutcome):
                    if state == "settled":
                        return "already_settled", None, False
                    # The first reason recorded on an open attempt stands: a later write (a
                    # cancellation arriving after a rate limit was recorded) keeps it, and the
                    # rejection fields are written with the reason or not at all.
                    connection.execute(
                        "UPDATE attempt SET outcome = ?, provider_error_type = ?, "
                        "rejection_class = ? "
                        "WHERE id = ? AND state = 'open' AND outcome IS NULL",
                        (outcome, provider_error_type, rejection_class, str(attempt_id)),
                    )
                    if outcome not in ("cancelled", "stream_closed"):
                        _clear_warm_prefix(connection, provider, account)
                    result = "still_open"
                elif isinstance(evidence, StreamUsageEstimate):
                    if state == "settled":
                        candidate = dict(stored_envelope) if stored_envelope else None
                        if candidate is not None:
                            candidate["basis"] = outcome
                            candidate["origin"] = "runtime"
                            candidate["source_ref"] = None
                            candidate["first_failure"] = stored_envelope.get("first_failure")
                            candidate["evidence"] = _stream_evidence_dict(evidence)
                        if (
                            old_outcome == outcome
                            and old_cost == cost_nusd
                            and candidate is not None
                            and _canonical_json(candidate) == _canonical_json(stored_envelope)
                        ):
                            return "already_settled", None, False
                        connection.execute(
                            "UPDATE account SET block_reason='settlement_conflict' WHERE provider=? AND name=?",
                            (provider, account),
                        )
                        _clear_warm_prefix(connection, provider, account)
                        conflict = (account, str(attempt_id))
                        result = "settled"
                    else:
                        prior_reasons = {
                            None,
                            "cancelled",
                            "stream_closed",
                            "transport_error",
                            "stream_truncated",
                            "stream_error",
                        }
                        if old_outcome not in prior_reasons or (
                            old_outcome is not None and old_outcome != evidence.original_reason
                        ):
                            connection.execute(
                                "UPDATE account SET block_reason='settlement_conflict' WHERE provider=? AND name=?",
                                (provider, account),
                            )
                            _clear_warm_prefix(connection, provider, account)
                            conflict = (account, str(attempt_id))
                            result = "still_open"
                        else:
                            quote_obj, supplied_inputs = self._validate_stream_estimate(
                                evidence, stored_envelope, stored_revision, stored_model
                            )
                            usage_data = {
                                name: getattr(evidence.counts, name)
                                for name in (
                                    "input_tokens",
                                    "cache_read_input_tokens",
                                    "cache_write_5m_tokens",
                                    "cache_write_1h_tokens",
                                    "output_tokens",
                                )
                            }
                            rate_data = {
                                name: {
                                    "numerator": getattr(evidence.rates, name).numerator,
                                    "denominator": getattr(evidence.rates, name).denominator,
                                }
                                for name in (
                                    "input",
                                    "cache_read",
                                    "cache_write_5m",
                                    "cache_write_1h",
                                    "output",
                                )
                            }
                            stream_data = {
                                "original_reason": evidence.original_reason,
                                "served_model": evidence.served_model,
                                "counts": usage_data,
                                "request_id": evidence.request_id,
                                "pricing_inputs": supplied_inputs,
                                "quote_origin": evidence.quote_origin,
                                "rates": rate_data,
                                "observed_cost_nusd": evidence.observed_cost_nusd,
                                "margin_tokens": evidence.margin_tokens,
                                "margin_nusd": evidence.margin_nusd,
                                "cost_nusd": evidence.cost_nusd,
                            }
                            evidence_json = _canonical_json(
                                {
                                    "schema_version": 1,
                                    "rule_revision": "adr0126-am9-2026-11-02-v1",
                                    "quote": quote_obj,
                                    "basis": outcome,
                                    "origin": "runtime",
                                    "source_ref": None,
                                    "first_failure": {
                                        "reason": old_outcome,
                                        "provider_error_type": old_type,
                                        "rejection_class": old_class,
                                    },
                                    "evidence": stream_data,
                                }
                            )
                            settled, adjustments, opened, _ = self._spend_parts(
                                connection, provider, account, month_utc
                            )
                            _require_account_total(
                                settled + cost_nusd,
                                adjustments,
                                opened - ceiling,
                                account=account,
                                attempt_id=attempt_id,
                            )
                            _, settled_at = _month_and_iso(self._clock)
                            connection.execute(
                                "UPDATE attempt SET state='settled', cost_nusd=?, usage_json=NULL, request_id=?, outcome=?, settled_at=?, settlement_evidence_json=? WHERE id=? AND state='open'",
                                (
                                    cost_nusd,
                                    evidence.request_id,
                                    outcome,
                                    settled_at,
                                    evidence_json,
                                    str(attempt_id),
                                ),
                            )
                            if cost_nusd > ceiling:
                                connection.execute(
                                    "UPDATE account SET block_reason='ceiling_exceeded' WHERE provider=? AND name=?",
                                    (provider, account),
                                )
                            if cost_nusd > ceiling or evidence.original_reason in (
                                "transport_error",
                                "stream_truncated",
                                "stream_error",
                            ):
                                _clear_warm_prefix(connection, provider, account)
                            result = "settled"
                elif isinstance(evidence, RejectionZero):
                    expected_reason = (
                        "request_rejected" if evidence.http_status == 400 else "provider_error"
                    )
                    compatible = self._rejection_compatible(
                        evidence, expected_reason, state, old_outcome, old_type, old_class, probe
                    )
                    self._check_probe_rejection(
                        probe, compatible, evidence, old_type, account, attempt_id
                    )
                    if not compatible:
                        connection.execute(
                            "UPDATE account SET block_reason = 'settlement_conflict' WHERE provider = ? AND name = ?",
                            (provider, account),
                        )
                        _clear_warm_prefix(connection, provider, account)
                        conflict = (account, str(attempt_id))
                        result = "still_open"
                    elif state == "settled":
                        stored_settlement = (
                            stored_envelope.get("evidence")
                            if isinstance(stored_envelope, dict)
                            else None
                        )
                        if isinstance(stored_envelope, dict) and isinstance(
                            stored_settlement, dict
                        ):
                            candidate = dict(stored_envelope)
                            candidate["evidence"] = dict(stored_settlement)
                            candidate["evidence"].update(
                                http_status=evidence.http_status,
                                provider_error_type=evidence.provider_error_type,
                                rejection_class=stored_settlement.get("rejection_class"),
                                original_reason=expected_reason,
                                cost_nusd=0,
                            )
                            identical = (
                                old_outcome == outcome
                                and old_cost == 0
                                and _canonical_json(candidate) == _canonical_json(stored_envelope)
                            )
                        else:
                            identical = False
                        result = "already_settled" if identical else "settled"
                        if result == "settled":
                            connection.execute(
                                "UPDATE account SET block_reason = 'settlement_conflict' WHERE provider = ? AND name = ?",
                                (provider, account),
                            )
                            _clear_warm_prefix(connection, provider, account)
                            conflict = (account, str(attempt_id))
                    else:
                        stored_class, stored_type = self._stored_rejection_fields(
                            evidence, old_outcome, old_type, old_class, probe
                        )
                        evidence_json = _canonical_json(
                            {
                                "schema_version": 1,
                                "rule_revision": "adr0126-am9-2026-11-02-v1",
                                "quote": stored_envelope.get("quote") if stored_envelope else None,
                                "basis": "rejection_zero",
                                "origin": "runtime",
                                "source_ref": None,
                                "first_failure": {
                                    "reason": old_outcome,
                                    "provider_error_type": old_type,
                                    "rejection_class": old_class,
                                },
                                "evidence": {
                                    "http_status": evidence.http_status,
                                    "provider_error_type": evidence.provider_error_type,
                                    "rejection_class": stored_class,
                                    "original_reason": expected_reason,
                                    "cost_nusd": 0,
                                },
                            }
                        )
                        _, settled_at = _month_and_iso(self._clock)
                        connection.execute(
                            "UPDATE attempt SET state='settled', cost_nusd=0, usage_json=NULL, request_id=NULL, outcome=?, settled_at=?, settlement_evidence_json=?, provider_error_type=?, rejection_class=? WHERE id=? AND state='open'",
                            (
                                outcome,
                                settled_at,
                                evidence_json,
                                stored_type,
                                stored_class,
                                str(attempt_id),
                            ),
                        )
                        _clear_warm_prefix(connection, provider, account)
                        if (
                            billing_rejection
                            and evidence.http_status == 400
                            and evidence.provider_error_type == "invalid_request_error"
                            and evidence.rejection_class
                            in ("credit_balance_low", "spend_limit_reached")
                        ):
                            _block_billing_rejection(
                                connection, provider, account, evidence.rejection_class
                            )
                            block_row = connection.execute(
                                "SELECT block_reason FROM account WHERE provider = ? AND name = ?",
                                (provider, account),
                            ).fetchone()
                            billing_reason = None if block_row is None else block_row[0]
                        result = "settled"
                elif state == "settled":
                    identical = (
                        old_outcome == outcome
                        and old_cost == cost_nusd
                        and old_usage == usage_json
                        and old_request == request_id
                    )
                    if identical:
                        return "already_settled", None, False
                    connection.execute(
                        "UPDATE account SET block_reason = 'settlement_conflict' "
                        "WHERE provider = ? AND name = ?",
                        (provider, account),
                    )
                    _clear_warm_prefix(connection, provider, account)
                    conflict = (account, str(attempt_id))
                    result = "settled"
                else:
                    settled, adjustments, opened, _ = self._spend_parts(
                        connection, provider, account, month_utc
                    )
                    _require_account_total(
                        settled + cost_nusd,
                        adjustments,
                        opened - ceiling,
                        account=account,
                        attempt_id=attempt_id,
                    )
                    _, settled_at = _month_and_iso(self._clock)
                    connection.execute(
                        """
                        UPDATE attempt
                        SET state = 'settled', cost_nusd = ?, usage_json = ?, request_id = ?,
                            outcome = ?, settled_at = ?,
                            provider_error_type = CASE WHEN ? THEN ? ELSE provider_error_type END
                        WHERE id = ? AND state = 'open'
                        """,
                        (
                            cost_nusd,
                            usage_json,
                            request_id,
                            outcome,
                            settled_at,
                            probe,
                            provider_error_type,
                            str(attempt_id),
                        ),
                    )
                    if isinstance(evidence, CompleteUsage) and cost_nusd > ceiling:
                        # A later bill still applies ordinary ceiling safety. Only the
                        # probe's own clear or failure mark is limited to the first result.
                        connection.execute(
                            "UPDATE account SET block_reason = 'ceiling_exceeded' "
                            "WHERE provider = ? AND name = ?",
                            (provider, account),
                        )
                        _clear_warm_prefix(connection, provider, account)
                    elif isinstance(evidence, CompleteUsage):
                        if cert is not None:
                            _record_warm_prefix(
                                connection,
                                provider,
                                account,
                                cert,
                                evidence,
                                created_at,
                                hour_after_key,
                                server_tools,
                            )
                    elif isinstance(evidence, ProvenNotSent) and not evidence.caller_cancelled:
                        _clear_warm_prefix(connection, provider, account)
                    result = "settled"
                if self._probe_disposition_due(first_probe_result, conflict, cost_nusd, ceiling):
                    assert probe_block is not None
                    cleared = self._apply_probe_block_disposition(
                        connection,
                        provider,
                        account,
                        attempt_id,
                        probe_block,
                        http_status,
                        provider_error_type,
                    )
            if conflict is not None:
                raise _routing_error(
                    RouterErrorCode.SETTLEMENT_CONFLICT,
                    account=conflict[0],
                    attempt_id=attempt_id,
                ) from None
        return result, billing_reason, cleared

    async def settle(
        self,
        attempt_id: UUID,
        evidence: Evidence,
        *,
        cert: str | None = None,
        hour_after_key: bool = False,
        server_tools: bool = False,
        http_status: int | None = None,
    ) -> SettleResult:
        """Apply evidence to an attempt using its stored account and month.

        With ``cert``, complete usage within the ceiling records or refreshes the
        account's warm prefix; ``hour_after_key`` and ``server_tools`` mark a request
        whose cached prefix length cannot be inferred from its token counts.
        """
        if http_status is not None and (
            type(http_status) is not int or not 100 <= http_status <= 599
        ):
            raise ValueError("invalid HTTP status")
        result, _, _ = await self._run(
            lambda: self._settle_sync(
                attempt_id, evidence, cert, hour_after_key, server_tools, http_status
            )
        )
        return result

    async def settle_billing_rejection(
        self,
        attempt_id: UUID,
        evidence: RejectionZero,
        *,
        http_status: int | None = None,
    ) -> tuple[SettleResult, str | None]:
        """Settle a billing rejection at zero and block its account in the same transaction.

        The first closure writes a block, keeping any existing block reason. Returns the
        settle result and the account's block reason read inside that transaction, or
        ``None`` when no closure happened.
        """
        if http_status is not None and (
            type(http_status) is not int or not 100 <= http_status <= 599
        ):
            raise ValueError("invalid HTTP status")
        result, block, _ = await self._run(
            lambda: self._settle_sync(
                attempt_id, evidence, http_status=http_status, billing_rejection=True
            )
        )
        return result, block

    async def settle_probe(
        self,
        attempt_id: UUID,
        evidence: Evidence,
        *,
        http_status: int | None,
        provider_error_type: str | None = None,
    ) -> bool:
        """Account for one outcome and report whether this transaction cleared its block."""
        if http_status is not None and (
            type(http_status) is not int or not 100 <= http_status <= 599
        ):
            raise ValueError("invalid HTTP status")
        _check_member("provider_error_type", provider_error_type, _PROVIDER_ERROR_TYPES)
        success = http_status is not None and 200 <= http_status < 300
        if isinstance(evidence, StreamUsageEstimate):
            raise ValueError("probe requires non-streaming evidence")
        if isinstance(evidence, ProvenNotSent) and http_status is not None:
            raise ValueError("an unsent probe cannot have an HTTP status")
        if isinstance(evidence, CompleteUsage) and not success:
            raise ValueError("probe usage requires a successful HTTP status")
        if isinstance(evidence, RejectionZero):
            if http_status != evidence.http_status or provider_error_type not in (
                None,
                evidence.provider_error_type,
            ):
                raise ValueError("probe status and typed rejection evidence must agree")
            provider_error_type = evidence.provider_error_type
        if isinstance(evidence, UnknownOutcome) and provider_error_type is None:
            provider_error_type = evidence.provider_error_type
        if success and provider_error_type is not None:
            raise ValueError("successful probe cannot have a provider error type")
        _, _, cleared = await self._run(
            lambda: self._settle_sync(
                attempt_id,
                evidence,
                http_status=http_status,
                probe=True,
                probe_error_type=provider_error_type,
            )
        )
        return cleared

    def _apply_probe_block_disposition(
        self,
        connection: sqlite3.Connection,
        provider: str,
        account: str,
        attempt_id: UUID,
        original_block: tuple[str, str | None, int | None, int | None],
        http_status: int | None,
        provider_error_type: str | None,
    ) -> bool:
        if http_status is None or not 200 <= http_status < 300:
            _, recorded_at = _month_and_iso(self._clock)
            connection.execute(
                """
                INSERT INTO probe_failure (
                    attempt_id, provider, account, recorded_at, http_status, provider_error_type
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (str(attempt_id), provider, account, recorded_at, http_status, provider_error_type),
            )
            return False
        current_block = self._account_block(connection, provider, account)
        if current_block[0] not in _BILLING_BLOCKS or current_block != original_block:
            return False
        return self._clear_block_in_transaction(
            connection,
            uuid5(_PROBE_UNBLOCK_NAMESPACE, str(attempt_id)),
            provider,
            account,
            f"probe:{attempt_id}",
        )

    def _block_sync(self, provider: str, account: str, reason: str) -> None:
        reason = _validate_reason(reason)
        with closing(self._connect()) as connection:
            with _transaction(connection):
                cursor = connection.execute(
                    "UPDATE account SET block_reason = ? WHERE provider = ? AND name = ?",
                    (reason, provider, account),
                )
                if cursor.rowcount == 0:
                    raise LookupError(account)
                _clear_warm_prefix(connection, provider, account)

    async def block(self, provider: str, account: str, reason: str) -> None:
        """Mark an existing account unavailable for new reservations."""
        await self._run(lambda: self._block_sync(provider, account, reason))

    def read_clock(self) -> datetime:
        """Return the instant the ledger's clock reads now, in UTC."""
        value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("clock must return an aware datetime")
        return value.astimezone(UTC)

    def _block_unless_cleared_sync(
        self, provider: str, account: str, reason: str, since: datetime
    ) -> bool:
        reason = _validate_reason(reason)
        with closing(self._connect()) as connection:
            with _transaction(connection):
                row = connection.execute(
                    "SELECT block_reason FROM account WHERE provider = ? AND name = ?",
                    (provider, account),
                ).fetchone()
                if row is None:
                    raise LookupError(account)
                if row[0] is not None:
                    return False
                clears = connection.execute(
                    "SELECT created_at FROM adjustment "
                    "WHERE provider = ? AND account = ? AND kind = 'unblock'",
                    (provider, account),
                ).fetchall()
                for (created_at,) in clears:
                    cleared_at = _aware_instant(created_at)
                    if cleared_at is not None and cleared_at >= since:
                        return False
                connection.execute(
                    "UPDATE account SET block_reason = ? WHERE provider = ? AND name = ?",
                    (reason, provider, account),
                )
                _clear_warm_prefix(connection, provider, account)
                return True

    async def block_unless_cleared_since(
        self, provider: str, account: str, reason: str, since: datetime
    ) -> bool:
        """Block an account for an earlier refusal unless it is blocked or was cleared since.

        Writes nothing, and returns False, when the account already has a block or an
        ``unblock`` adjustment for it is dated at or after ``since`` (ADR-0126 Amendment 17).
        Returns True when the block was written.
        """
        if not isinstance(since, datetime) or since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("since must be an aware datetime")
        return await self._run(
            lambda: self._block_unless_cleared_sync(provider, account, reason, since)
        )

    @staticmethod
    def _adjustment_row(connection: sqlite3.Connection, adjustment_id: UUID) -> tuple | None:
        return connection.execute(
            """
            SELECT kind, attempt_id, provider, account, month_utc, delta_nusd, source_ref
            FROM adjustment WHERE id = ?
            """,
            (str(adjustment_id),),
        ).fetchone()

    @staticmethod
    def _insert_adjustment(
        connection: sqlite3.Connection,
        adjustment_id: UUID,
        kind: str,
        attempt_id: UUID | None,
        provider: str,
        account: str,
        month_utc: str | None,
        delta_nusd: int,
        source_ref: str,
        created_at: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO adjustment(
                id, kind, attempt_id, provider, account, month_utc,
                delta_nusd, source_ref, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(adjustment_id),
                kind,
                None if attempt_id is None else str(attempt_id),
                provider,
                account,
                month_utc,
                delta_nusd,
                source_ref,
                created_at,
            ),
        )

    def _reconcile_sync(
        self,
        adjustment_id: UUID,
        attempt_id: UUID,
        cost_nusd: int,
        source_ref: str,
    ) -> None:
        cost_nusd = _checked_int(cost_nusd, minimum=0, maximum=INT64_MAX, label="cost")
        source_ref = _validate_source(source_ref)
        with closing(self._connect()) as connection:
            with _transaction(connection):
                attempt = connection.execute(
                    """
                    SELECT provider, account, month_utc, state, cost_nusd, outcome
                    FROM attempt WHERE id = ?
                    """,
                    (str(attempt_id),),
                ).fetchone()
                if attempt is None:
                    raise LookupError(str(attempt_id))
                provider, account, month_utc, state, old_cost, old_outcome = attempt
                expected = (
                    "reconciliation",
                    str(attempt_id),
                    provider,
                    account,
                    month_utc,
                    0,
                    source_ref,
                )
                existing = self._adjustment_row(connection, adjustment_id)
                if existing is not None:
                    if (
                        existing == expected
                        and old_outcome == "reconciled"
                        and old_cost == cost_nusd
                    ):
                        return
                    raise _routing_error(
                        RouterErrorCode.SETTLEMENT_CONFLICT,
                        account=account,
                        attempt_id=attempt_id,
                    )
                if state != "open":
                    raise _routing_error(
                        RouterErrorCode.SETTLEMENT_CONFLICT,
                        account=account,
                        attempt_id=attempt_id,
                    )
                settled, adjustments, opened, _ = self._spend_parts(
                    connection, provider, account, month_utc
                )
                attempt_ceiling = connection.execute(
                    "SELECT ceiling_nusd FROM attempt WHERE id = ?", (str(attempt_id),)
                ).fetchone()[0]
                _require_account_total(
                    settled + cost_nusd,
                    adjustments,
                    opened - attempt_ceiling,
                    account=account,
                    attempt_id=attempt_id,
                )
                _, settled_at = _month_and_iso(self._clock)
                self._reconcile_open_attempt(
                    connection,
                    attempt_id,
                    provider,
                    account,
                    month_utc,
                    cost_nusd,
                    adjustment_id,
                    source_ref,
                    settled_at,
                )

    async def reconcile(
        self,
        adjustment_id: UUID,
        attempt_id: UUID,
        cost_nusd: int,
        source_ref: str,
    ) -> None:
        """Settle an open attempt and record its source reference atomically."""
        await self._run(
            lambda: self._reconcile_sync(adjustment_id, attempt_id, cost_nusd, source_ref)
        )

    def _account_exists(self, connection: sqlite3.Connection, provider: str, account: str) -> None:
        if (
            connection.execute(
                "SELECT 1 FROM account WHERE provider = ? AND name = ?", (provider, account)
            ).fetchone()
            is None
        ):
            raise LookupError(account)

    def _adjust_sync(
        self,
        adjustment_id: UUID,
        provider: str,
        account: str,
        month_utc: str,
        delta_nusd: int,
        source_ref: str,
        attempt_id: UUID | None,
    ) -> None:
        month_utc = _validate_month(month_utc)
        delta_nusd = _checked_int(
            delta_nusd, minimum=_INT64_MIN, maximum=INT64_MAX, label="adjustment"
        )
        source_ref = _validate_source(source_ref)
        with closing(self._connect()) as connection:
            with _transaction(connection):
                expected = (
                    "correction",
                    None if attempt_id is None else str(attempt_id),
                    provider,
                    account,
                    month_utc,
                    delta_nusd,
                    source_ref,
                )
                existing = self._adjustment_row(connection, adjustment_id)
                if existing is not None:
                    if existing == expected:
                        return
                    raise _routing_error(
                        RouterErrorCode.SETTLEMENT_CONFLICT,
                        account=account,
                        attempt_id=attempt_id,
                    )
                self._account_exists(connection, provider, account)
                settled, adjustments, opened, _ = self._spend_parts(
                    connection, provider, account, month_utc
                )
                updated_adjustments = adjustments + delta_nusd
                if settled + updated_adjustments < 0:
                    raise ValueError("adjustment would make settled spend negative")
                _require_account_total(
                    settled,
                    updated_adjustments,
                    opened,
                    account=account,
                    attempt_id=attempt_id,
                )
                _, created_at = _month_and_iso(self._clock)
                self._insert_adjustment(
                    connection,
                    adjustment_id,
                    "correction",
                    attempt_id,
                    provider,
                    account,
                    month_utc,
                    delta_nusd,
                    source_ref,
                    created_at,
                )

    async def adjust(
        self,
        adjustment_id: UUID,
        provider: str,
        account: str,
        month_utc: str,
        delta_nusd: int,
        source_ref: str,
        attempt_id: UUID | None = None,
    ) -> None:
        """Record a sourced correction for one account and UTC month."""
        await self._run(
            lambda: self._adjust_sync(
                adjustment_id,
                provider,
                account,
                month_utc,
                delta_nusd,
                source_ref,
                attempt_id,
            )
        )

    def _clear_block_in_transaction(
        self,
        connection: sqlite3.Connection,
        adjustment_id: UUID,
        provider: str,
        account: str,
        source_ref: str,
    ) -> bool:
        source_ref = _validate_source(source_ref)
        self._account_exists(connection, provider, account)
        expected = ("unblock", None, provider, account, None, 0, source_ref)
        existing = self._adjustment_row(connection, adjustment_id)
        if existing is not None:
            if existing == expected:
                return False
            raise _routing_error(RouterErrorCode.SETTLEMENT_CONFLICT, account=account)
        _, created_at = _month_and_iso(self._clock)
        self._insert_adjustment(
            connection,
            adjustment_id,
            "unblock",
            None,
            provider,
            account,
            None,
            0,
            source_ref,
            created_at,
        )
        blocked = connection.execute(
            "SELECT block_reason FROM account WHERE provider = ? AND name = ?",
            (provider, account),
        ).fetchone()
        connection.execute(
            "UPDATE account SET block_reason = NULL WHERE provider = ? AND name = ?",
            (provider, account),
        )
        if blocked is not None and blocked[0] is not None:
            _clear_warm_prefix(connection, provider, account)

        return blocked is not None and blocked[0] is not None

    def _clear_block_sync(
        self,
        adjustment_id: UUID,
        provider: str,
        account: str,
        source_ref: str,
    ) -> None:
        with closing(self._connect()) as connection:
            with _transaction(connection):
                self._clear_block_in_transaction(
                    connection, adjustment_id, provider, account, source_ref
                )

    async def clear_block(
        self,
        adjustment_id: UUID,
        provider: str,
        account: str,
        source_ref: str,
    ) -> None:
        """Clear an account mark and persist the source reference."""
        await self._run(
            lambda: self._clear_block_sync(adjustment_id, provider, account, source_ref)
        )

    def _status_sync(self, provider: str, month_utc: str | None) -> tuple[AccountStatus, ...]:
        with closing(self._connect()) as connection:
            if month_utc is None:
                month_utc, _ = _month_and_iso(self._clock)
            else:
                month_utc = _validate_month(month_utc)
            accounts = connection.execute(
                "SELECT name, block_reason FROM account WHERE provider = ? ORDER BY name",
                (provider,),
            ).fetchall()
            statuses: list[AccountStatus] = []
            for name, block_reason in accounts:
                budget_row = connection.execute(
                    """
                    SELECT budget_nusd FROM month
                    WHERE provider = ? AND name = ? AND month_utc = ?
                    """,
                    (provider, name, month_utc),
                ).fetchone()
                settled, adjustments, opened, _ = self._spend_parts(
                    connection, provider, name, month_utc
                )
                if (
                    not _INT64_MIN <= settled <= INT64_MAX
                    or not _INT64_MIN <= adjustments <= INT64_MAX
                    or not 0 <= opened <= INT64_MAX
                    or settled + adjustments > INT64_MAX
                    or settled + adjustments + opened > INT64_MAX
                ):
                    raise _routing_error(RouterErrorCode.LEDGER_UNAVAILABLE, account=name)
                statuses.append(
                    AccountStatus(
                        provider,
                        name,
                        month_utc,
                        None if budget_row is None else budget_row[0],
                        settled,
                        adjustments,
                        opened,
                        connection.execute(
                            """
                            SELECT COUNT(*) FROM attempt
                            WHERE provider = ? AND account = ? AND month_utc = ?
                              AND state = 'open'
                            """,
                            (provider, name, month_utc),
                        ).fetchone()[0],
                        block_reason,
                    )
                )
            return tuple(statuses)

    async def status(
        self,
        provider: str,
        month_utc: str | None = None,
    ) -> tuple[AccountStatus, ...]:
        """Return accounting totals for every account of a provider."""
        return await self._run(lambda: self._status_sync(provider, month_utc))
